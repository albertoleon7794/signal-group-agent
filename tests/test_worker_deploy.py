"""tools/workerdeploy.py (worker-deploy, blue/green B9.8) against a fake Host: a simulated signal-worker unit whose
dispatchers write leader.json, status.json and worker.log the way worker/dispatch.py does, react to SIGUSR1
with a handover and restart on whatever `current` names. Nothing here runs systemctl, signals a real process
or touches ~/.signal-agent*: every path is in a temp dir, and the clock is fake."""
import hashlib, io, json, os, shutil, signal, subprocess, sys, tempfile, unittest

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tools"))
import workerdeploy  # noqa: E402
import release  # noqa: E402

T0 = 1_800_000_000.0
SRC = {}


def _git(repo, *args):
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@x",
               GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@x", HOME=SRC["home"])
    for k in [k for k in env if k.startswith("GIT_CONFIG_") and k != "GIT_CONFIG_NOSYSTEM"]:
        env.pop(k)
    r = subprocess.run(["git", "-C", repo, *args], env=env, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(r.stderr)
    return r.stdout.strip()


def setUpModule():
    """A tiny repo: A, then B on top of A (a fast-forward), and C on a side branch from A (not one)."""
    base = tempfile.mkdtemp(prefix="sga-workerdeploy-src-")
    SRC.update(base=base, home=os.path.join(base, "home"), repo=os.path.join(base, "repo"))
    os.makedirs(SRC["home"])
    _git(base, "init", "-q", "-b", "main", SRC["repo"])
    for name in ("A", "B"):
        with open(os.path.join(SRC["repo"], "f"), "a") as fh:
            fh.write(name + "\n")
        _git(SRC["repo"], "add", "-A")
        _git(SRC["repo"], "commit", "-q", "-m", name)
        SRC[name] = _git(SRC["repo"], "rev-parse", "HEAD")
    _git(SRC["repo"], "checkout", "-q", "-b", "side", SRC["A"])
    with open(os.path.join(SRC["repo"], "g"), "w") as fh:
        fh.write("C\n")
    _git(SRC["repo"], "add", "-A")
    _git(SRC["repo"], "commit", "-q", "-m", "C")
    SRC["C"] = _git(SRC["repo"], "rev-parse", "HEAD")


def tearDownModule():
    shutil.rmtree(SRC["base"], True)


def fake_fingerprint(w, rel_dir):
    """What `<rel>/session/launch.sh --fingerprint` prints, simulated: the prompt hash is the release's template,
    the settings hash is `w.settings[sha12]` (default s0); the prompt is approved unless sha12 is in w.unapproved."""
    rel = os.path.basename(rel_dir)
    try:
        with open(os.path.join(rel_dir, "session", "first-prompt.md.template"), "rb") as fh:
            prompt = hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        prompt = None
    d = {"settings": w.settings.get(rel, "s0"), "mcp": "m0", "prompt": prompt, "cmd": ["claude"]}
    d["fingerprint"] = hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()
    d.update(release=rel, prompt_approved=rel not in w.unapproved)
    return d


class World:
    """The signal-worker unit and its dispatchers, simulated. `behaviour[sha12]` is how a dispatcher of that
    release acts: ok, refuse-handover, 78-version, 78-outside, die-later, not-adopt."""

    def __init__(self, p):
        self.p, self.t = p, 0.0
        self.procs, self.main, self.active, self.code = {}, 0, "inactive", ""
        self.behaviour, self.sched, self.signals, self.calls = {}, [], [], []
        self.tasks, self.units, self.unit_exec = [], [], {}
        self.next_pid, self.usermgr = 4000, {"ok": True, "reason": "running, 0 failed unit(s)"}
        self.check_ok, self.canread_rc, self.pre_b9 = True, {}, False
        self.settings, self.unapproved, self.tty, self.approve = {}, set(), False, True   # B9.9: the session

    def log(self, event, **kw):
        os.makedirs(self.p.data, exist_ok=True)
        with open(self.p.worker_log, "a") as fh:
            fh.write(json.dumps({"at": workerdeploy.iso(T0 + self.t), "event": event, **kw}) + "\n")

    def write(self, path, obj):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump(obj, fh)

    def leader(self):
        return workerdeploy.read_json(self.p.leader) or {}

    def at(self, dt, fn):
        self.sched.append((self.t + dt, fn))

    def tick(self):
        due = sorted([x for x in self.sched if x[0] <= self.t], key=lambda x: x[0])
        self.sched = [x for x in self.sched if x[0] > self.t]
        for _, fn in due:
            fn()
        ld = self.leader()
        if ld.get("pid") in self.procs and not self.pre_b9:      # the heartbeat
            st = workerdeploy.read_json(self.p.status) or {}
            st["updated_at"] = workerdeploy.iso(T0 + self.t)
            self.write(self.p.status, st)

    def start(self, release12=None):
        """systemd starts bin/dispatcher: it resolves `current` once."""
        rel = release12 or release.current(self.p.home)
        how = self.behaviour.get(rel, "ok")
        if how in ("78-version", "78-outside"):
            self.log("state-version-refused" if how == "78-version" else "refused-outside-unit",
                     error="tasks/x.json is version 9" if how == "78-version" else None,
                     cgroup="/user.slice/other.scope" if how == "78-outside" else None)
            self.main, self.active, self.code = 0, "failed", "78"
            return
        pid, self.next_pid = self.next_pid, self.next_pid + 1
        self.procs[pid] = int(1000 + self.t * 100)
        prev = self.leader()
        epoch = (prev.get("epoch") or 0) + 1
        self.write(self.p.leader, {"_schema": 1, "epoch": epoch, "pid": pid, "start": self.procs[pid],
                                   "release": rel, "at": workerdeploy.iso(T0 + self.t)})
        self.write(self.p.status, {"pid": pid, "proc_start": self.procs[pid], "leader_epoch": epoch, "release": rel,
                                   "updated_at": workerdeploy.iso(T0 + self.t), "state": "running"})
        self.main, self.active, self.code = pid, "active", ""
        ho = workerdeploy.read_json(os.path.join(self.p.state, "handover.json")) or {}
        self.log("leader", epoch=epoch, release=rel, previous=prev.get("epoch"), handover=ho.get("tasks"))
        ids = ho.get("tasks") or []
        if how == "not-adopt" and ids:
            self.log("handover-not-adopted", ids=ids)
        elif ids:
            self.log("adopted", ids=ids, epoch=epoch)
            self.log("build-adopted", id=ids[0], n=1)
        if how == "die-later":
            self.at(30, lambda: self.exit(pid, "crash", restart=True))

    def exit(self, pid, reason, restart):
        if pid not in self.procs:
            return
        del self.procs[pid]
        self.log("dispatcher-stop", pid=pid, reason=reason)
        self.main, self.active = 0, "activating"
        if restart:
            self.at(5, self.start)

    def signal(self, pid, sig):
        self.signals.append((pid, sig))
        if sig != signal.SIGUSR1 or pid not in self.procs:
            return
        if self.pre_b9:                             # no handler: the default action kills it
            del self.procs[pid]
            self.main, self.active = 0, "inactive"
            return
        ld = self.leader()
        if self.behaviour.get(ld.get("release")) == "refuse-handover":
            self.at(3, lambda: self.log("handover-refused", busy=["t1"], waited_s=600))
            return

        def go():
            self.write(os.path.join(self.p.state, "handover.json"), {"epoch": ld["epoch"], "tasks": self.tasks})
            self.log("handover", ids=self.tasks, epoch=ld["epoch"])
            self.exit(pid, "handover", restart=True)
        self.at(2, go)


class FakeHost(workerdeploy.Host):
    def __init__(self, w):
        self.w = w

    def run(self, argv, timeout=120, env=None, cwd=None):
        w, a = self.w, list(argv)
        w.calls.append(a)
        if a[0] == "git":
            return subprocess.run(a, capture_output=True, text=True, env=dict(os.environ, HOME=SRC["home"]))
        if len(a) > 2 and a[1].endswith("session/launch.sh") and a[2] == "--fingerprint":
            return subprocess.CompletedProcess(a, 0, json.dumps(fake_fingerprint(w, os.path.dirname(
                os.path.dirname(a[1])))) + "\n", "")
        script = next((x for x in a if x.endswith(".py")), "")
        rel = os.path.basename(os.path.dirname(os.path.dirname(script)))
        if script.endswith("usermgr.py"):
            return subprocess.CompletedProcess(a, 0 if w.usermgr["ok"] else 1, json.dumps(w.usermgr), "")
        if script.endswith("dispatch.py") and "--check" in a:
            rep = {"ok": w.check_ok, "problems": [] if w.check_ok else ["config: bad"], "migrations": []}
            return subprocess.CompletedProcess(a, 0 if w.check_ok else 1, json.dumps(rep), "")
        if script.endswith("dispatch.py") and "--shadow" in a:
            return subprocess.CompletedProcess(a, 0, json.dumps({"ok": True, "stub_calls": [], "refused": []}), "")
        if script.endswith("statefmt.py") and "ranges" in a:
            return subprocess.CompletedProcess(a, 0, '{"registry": 1, "files": {}}', "")
        if script.endswith("statefmt.py") and "can-read" in a:
            rc = w.canread_rc.get(rel, 0)
            return subprocess.CompletedProcess(a, rc, "ok\n" if rc == 0 else "leader: version 2 is outside 0..1\n", "")
        return subprocess.CompletedProcess(a, 0, "", "")

    def run_interactive(self, argv):
        self.w.calls.append(["interactive", *argv])
        if argv[1].endswith("session/launch.sh") and "--approve-prompt" in argv:
            if not self.w.approve:
                return 1
            self.w.unapproved.discard(os.path.basename(os.path.dirname(os.path.dirname(argv[1]))))
        return 0

    def systemctl(self, *args, timeout=30):
        w, a = self.w, list(args)
        w.calls.append(["systemctl", *a])
        out = ""
        if a[0] == "show" and a[-1] == workerdeploy.UNIT:
            out = {"MainPID": str(w.main), "ActiveState": w.active, "ExecMainStatus": w.code}.get(a[2], "")
        elif a[0] == "show":
            out = w.unit_exec.get(a[-1], "")
        elif a[0] == "list-units":
            out = "".join(f"{u} loaded active running x\n" for u in w.units)
        elif a[0] == "reset-failed" and w.active == "failed":
            w.active, w.code = "inactive", ""
        elif a[0] == "start":
            w.at(1, w.start)
        elif a[0] == "stop":
            for pid in list(w.procs):
                w.exit(pid, "signal", restart=False)
            w.main, w.active = 0, "inactive"
        return subprocess.CompletedProcess(a, 0, out + "\n", "")

    def kill(self, pid, sig):
        self.w.signal(pid, sig)

    def proc_start(self, pid):
        return self.w.procs.get(pid)

    def time(self):
        return T0 + self.w.t

    def monotonic(self):
        return self.w.t

    def sleep(self, s):
        self.w.t += max(s, 0.01)
        self.w.tick()

    def mem_available_gib(self):
        return 20.0

    def load1(self):
        return 1.0

    def nproc(self):
        return 8

    def free_gib(self, path):
        return 100.0

    def isatty(self):
        return self.w.tty


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sga-workerdeploy-")
        self.addCleanup(self._rm)
        env = {"SIGNAL_AGENT_HOME": os.path.join(self.dir, "home", ".signal-agent"),
               "SIGNAL_AGENT_DATA": os.path.join(self.dir, "home", ".signal-agent-data"),
               "SW_STATE_DIR": os.path.join(self.dir, "state"), "SW_RO_DIR": os.path.join(self.dir, "ro"),
               "SAS_SYSTEMD_USER_DIR": os.path.join(self.dir, "units"),
               "SW_DEPLOY_LOG_DIR": os.path.join(self.dir, "scratch"), "SW_DEPLOY_TMP": os.path.join(self.dir, "tmp"),
               # B9.9: the session's state dir and signal-agent-start's bin dir, never the real ones
               "SAS_STATE_DIR": os.path.join(self.dir, "session-state"), "SIGNAL_AGENT_BIN_DIR": os.path.join(self.dir, "bin")}
        for d in ("SIGNAL_AGENT_HOME", "SW_DEPLOY_LOG_DIR", "SW_DEPLOY_TMP"):
            os.makedirs(env[d])
        saved = {k: os.environ.get(k) for k in list(env) + ["SW_VARTMP_TIDY", "SW_DEPLOY_POLL_SECONDS",
                                                             "SW_HANDOVER_DEFER_SECONDS", "SW_RELAUNCH_READY_SECONDS",
                                                             "SW_RELAUNCH_POLL_SECONDS", "SW_RELAUNCH_FP_SECONDS"]}
        os.environ.update(env, SW_VARTMP_TIDY="none", SW_DEPLOY_POLL_SECONDS="1", SW_HANDOVER_DEFER_SECONDS="60")
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in saved.items()])
        self.p = workerdeploy.Paths()
        os.makedirs(self.p.unit_dir)
        with open(self.p.unit_file, "w") as fh:              # the persistent unit (the bootstrap wrote it)
            fh.write(f'[Service]\nEnvironment="SIGNAL_AGENT_HOME={self.p.home}"\n'
                     f'Environment="SIGNAL_AGENT_DATA={self.p.data}"\nRestart=always\n')
        os.makedirs(self.p.unit_file + ".d")                 # the other dirs, as a drop-in (B9.13 checks them)
        with open(os.path.join(self.p.unit_file + ".d", "test.conf"), "w") as fh:
            fh.write(f'[Service]\nEnvironment="SW_STATE_DIR={self.p.state}" "SW_RO_DIR={self.p.ro}"\n'
                     "Environment=SW_HANDOVER_DEFER_SECONDS=60\n")
        self.w = World(self.p)
        self.host = FakeHost(self.w)
        self.prompts = {}

    def _rm(self):
        release._writable(self.dir)
        shutil.rmtree(self.dir, True)

    def builder(self, repo, sha, home=None, ro=None, env=None, log=None):
        d = os.path.join(release.releases_dir(home), sha[:12])
        for sub in ("worker", "session", "scripts"):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
        for f in ("worker/dispatch.py", "worker/statefmt.py", "scripts/send.py"):
            open(os.path.join(d, f), "w").close()
        with open(os.path.join(d, "session", "first-prompt.md.template"), "w") as fh:
            fh.write(self.prompts.get(sha[:12], "prompt\n"))
        with open(os.path.join(d, "RELEASE.json"), "w") as fh:
            json.dump({"sha": sha, "sha12": sha[:12], "ref": "x", "built_at": workerdeploy.iso(T0 + self.w.t)}, fh)
        self.w.t += 1
        return d

    def run_tool(self, *argv):
        self.out = []
        rc = workerdeploy.main(list(argv), host=self.host, paths=self.p, builder=self.builder, out=self.out.append)
        self.text = "\n".join(self.out)
        return rc

    def blue(self, sha=None, tasks=()):
        """A B9 leader on release `sha` (default A), already running, and the agent's session launched from it."""
        sha = sha or SRC["A"]
        self.builder(SRC["repo"], sha, home=self.p.home)
        release.switch(sha[:12], self.p.home, log=lambda m: None)
        self.w.tasks = list(tasks)
        self.w.start()
        self.session_launched(sha[:12])
        return self.w.main

    def session_launched(self, rel12, pid=999, **kw):
        """session-fingerprint.json as launch.sh writes it when it starts claude from release rel12."""
        fp = fake_fingerprint(self.w, self.p.rel(rel12))
        fp.pop("prompt_approved")
        fp.update(pid=pid, launched_at=workerdeploy.iso(T0 + self.w.t), **kw)
        self.w.write(self.p.session_fp, fp)
        return fp

    def deploy(self, sha=None, *more):
        return self.run_tool(sha or SRC["B"], "--repo", SRC["repo"], "--skip-tests", "--execute", "--yes",
                             "--probation", "30", *more)

    def events(self):
        d = self.p.events
        out = []
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            with open(os.path.join(d, n)) as fh:
                out.append(json.load(fh))
        return out

    def deploys(self):
        try:
            with open(self.p.deploys) as fh:
                return [json.loads(ln) for ln in fh]
        except OSError:
            return []

    def snapshot(self):
        out = {}
        for root in (os.path.join(self.dir, "home"), self.p.state, os.path.join(self.dir, "scratch"),
                     os.path.join(self.dir, "units"), os.path.join(self.dir, "ro")):
            for d, _, fs in os.walk(root):
                for f in fs:
                    p = os.path.join(d, f)
                    out[p] = os.lstat(p).st_mtime_ns
        return out


class DryRun(Base):
    def test_dry_run_writes_nothing_and_signals_nothing(self):
        pid = self.blue(tasks=["t1"])
        before = self.snapshot()
        rc = self.run_tool(SRC["B"], "--repo", SRC["repo"], "--skip-tests")
        self.assertEqual(rc, 0, self.text)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.w.signals, [])
        self.assertEqual(release.current(self.p.home), SRC["A"][:12])
        self.assertIn("[9/12] leader ok", self.text)
        self.assertIn("dry run: nothing flipped or signalled", self.text)
        self.assertEqual(os.listdir(os.path.join(self.dir, "tmp")), [])       # its own temp dir is gone
        self.assertEqual(self.w.main, pid)


class Gates(Base):
    def test_unhealthy_user_manager_refuses_with_the_fix(self):
        self.blue()
        self.w.usermgr = {"ok": False, "reason": "the user systemd manager has 34000 failed units"}
        rc = self.deploy()
        self.assertEqual(rc, 1)
        self.assertIn("[2/12] user manager FAIL", self.text)
        self.assertIn("systemctl --user reset-failed", self.text)
        self.assertEqual(self.w.signals, [])
        self.assertEqual(release.current(self.p.home), SRC["A"][:12])

    def test_pre_b9_dispatcher_is_refused_and_never_signalled(self):
        self.w.pre_b9 = True
        self.w.procs[3000] = 77
        self.w.main = 3000
        self.w.write(self.p.status, {"pid": 3000, "proc_start": 77, "harness_commit": SRC["A"]})
        rc = self.deploy()
        self.assertEqual(rc, 1)
        self.assertIn("pre-B9", self.text)
        self.assertIn("--bootstrap", self.text)
        self.assertEqual(self.w.signals, [])
        self.assertIn(3000, self.w.procs)

    def test_pid_mismatch_between_status_leader_and_mainpid_refuses(self):
        self.blue()
        self.w.main = 9999
        self.w.procs[9999] = 5
        rc = self.deploy()
        self.assertEqual(rc, 1)
        self.assertIn("pids disagree", self.text)
        self.assertEqual(self.w.signals, [])

    def test_no_persistent_unit_refuses_and_points_at_the_bootstrap(self):
        self.blue()
        os.remove(self.p.unit_file)
        self.assertEqual(self.deploy(), 1)
        self.assertIn("run the bootstrap first", self.text)
        self.assertEqual(self.w.signals, [])

    def test_non_fast_forward_refuses_unless_allowed(self):
        self.blue(SRC["B"])
        self.assertEqual(self.deploy(SRC["C"]), 1)
        self.assertIn("does not fast-forward", self.text)
        self.assertEqual(self.deploy(SRC["C"], "--allow-non-ff"), 0, self.text)

    def test_check_failure_refuses_before_any_flip(self):
        self.blue()
        self.w.check_ok = False
        self.assertEqual(self.deploy(), 1)
        self.assertIn("[5/12] G2 dispatch.py --check FAIL: config: bad", self.text)
        self.assertEqual(release.current(self.p.home), SRC["A"][:12])
        self.assertEqual(self.deploys()[-1]["result"], "refused")

    def test_rollback_unsafe_state_refuses(self):
        self.blue()
        self.w.canread_rc[SRC["B"][:12]] = 1
        self.assertEqual(self.deploy(), 1)
        self.assertIn("[7/12] G4 statefmt can-read both ways FAIL: rollback", self.text)
        self.assertEqual(self.w.signals, [])

    def test_prompt_template_change_is_noticed(self):
        self.blue()
        self.prompts[SRC["B"][:12]] = "a new prompt\n"
        self.assertEqual(self.deploy(), 0, self.text)
        self.assertIn("relaunch needed (prompt changed)", self.text)
        self.assertIn("worker-deploy --relaunch --execute", self.text)


class Cutover(Base):
    def test_success_flips_signals_the_right_pid_and_records(self):
        pid = self.blue(tasks=["t1", "t2"])
        rc = self.deploy()
        self.assertEqual(rc, 0, self.text)
        self.assertEqual(self.w.signals, [(pid, signal.SIGUSR1)])
        self.assertEqual(release.current(self.p.home), SRC["B"][:12])
        self.assertEqual(release.previous(self.p.home), SRC["A"][:12])
        ld = self.w.leader()
        self.assertEqual((ld["epoch"], ld["release"]), (2, SRC["B"][:12]))
        self.assertIn("2 task(s) handed over", self.text)
        self.assertIn("2 task(s) adopted, 1 build(s) adopted", self.text)
        ev = self.events()
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["kind"], "deploy")
        self.assertTrue(ev[0]["text"].startswith("DEPLOY ok: harness"), ev[0]["text"])
        d = self.deploys()[-1]
        self.assertEqual((d["result"], d["from"], d["to"], d["adopted"]), ("ok", SRC["A"][:12], SRC["B"][:12],
                                                                         ["t1", "t2"]))
        logs = os.listdir(os.path.join(self.dir, "scratch"))
        self.assertEqual(len(logs), 1)
        self.assertTrue(logs[0].endswith("-worker-deploy-log.md"))

    def test_blue_refuses_the_handover_and_current_flips_back(self):
        pid = self.blue()
        self.w.behaviour[SRC["A"][:12]] = "refuse-handover"
        rc = self.deploy()
        self.assertEqual(rc, 3, self.text)
        self.assertIn("refused", self.text)
        self.assertEqual(release.current(self.p.home), SRC["A"][:12])
        self.assertIn(pid, self.w.procs)
        self.assertEqual(self.w.leader()["epoch"], 1)
        self.assertIn("DEPLOY FAILED, rolled back", self.events()[-1]["text"])

    def _green_78(self, how, cause):
        self.blue(tasks=["t1"])
        self.w.behaviour[SRC["B"][:12]] = how
        rc = self.deploy()
        self.assertEqual(rc, 3, self.text)
        self.assertIn(f"exit 78: {cause}", self.text)
        self.assertIn("reset-failed", [c[1] for c in self.w.calls if c[0] == "systemctl"])
        self.assertEqual(release.current(self.p.home), SRC["A"][:12])
        ld = self.w.leader()
        self.assertEqual((ld["release"], ld["epoch"]), (SRC["A"][:12], 2))
        self.assertIn(cause, self.deploys()[-1]["reason"])

    def test_green_exit_78_state_version_is_told_apart_and_rolled_back(self):
        self._green_78("78-version", "state-version-refused")

    def test_green_exit_78_outside_unit_is_told_apart_and_rolled_back(self):
        self._green_78("78-outside", "refused-outside-unit")

    def test_probation_failure_rolls_back_with_a_handover_to_the_old_release(self):
        self.blue()
        self.w.behaviour[SRC["B"][:12]] = "die-later"
        rc = self.run_tool(SRC["B"], "--repo", SRC["repo"], "--skip-tests", "--execute", "--yes", "--probation", "120")
        self.assertEqual(rc, 3, self.text)
        self.assertIn("restarted or died", self.text)
        self.assertEqual(release.current(self.p.home), SRC["A"][:12])
        self.assertEqual(self.w.leader()["release"], SRC["A"][:12])
        self.assertEqual(self.deploys()[-1]["result"], "rolled-back")

    def test_handover_not_adopted_fails_probation_and_green_hands_back(self):
        self.blue(tasks=["t1"])
        self.w.behaviour[SRC["B"][:12]] = "not-adopt"
        rc = self.deploy()
        self.assertEqual(rc, 3, self.text)
        self.assertIn("handover-not-adopted", self.text)
        sigs = [s for s in self.w.signals if s[1] == signal.SIGUSR1]
        self.assertEqual(len(sigs), 2)                 # blue, then green handing back
        self.assertEqual(self.w.leader()["release"], SRC["A"][:12])

    def test_no_dispatcher_running_flips_and_starts_the_unit(self):
        self.builder(SRC["repo"], SRC["A"], home=self.p.home)
        release.switch(SRC["A"][:12], self.p.home, log=lambda m: None)
        rc = self.deploy()
        self.assertEqual(rc, 0, self.text)
        self.assertEqual(self.w.signals, [])
        self.assertIn(["systemctl", "start", "signal-worker"], self.w.calls)
        self.assertEqual(self.w.leader()["release"], SRC["B"][:12])

    def test_rollback_command_goes_back_to_previous(self):
        self.blue()
        self.assertEqual(self.deploy(), 0, self.text)
        rc = self.run_tool("--rollback", "--execute", "--yes", "--probation", "10")
        self.assertEqual(rc, 0, self.text)
        self.assertEqual(release.current(self.p.home), SRC["A"][:12])
        self.assertEqual(self.w.leader()["epoch"], 3)
        self.assertEqual(self.deploys()[-1]["kind"], "rollback")

    def test_execute_without_a_terminal_or_yes_refuses(self):
        self.blue()
        rc = self.run_tool(SRC["B"], "--repo", SRC["repo"], "--skip-tests", "--execute")
        self.assertEqual(rc, 1)
        self.assertIn("pass --yes", self.text)
        self.assertEqual(self.w.signals, [])


class StatusAndGc(Base):
    def test_status_lists_task_and_build_units(self):
        self.blue()
        self.w.units = ["wktask-t1.service", "wkbuild-t1-1.service"]
        self.assertEqual(self.run_tool("--status"), 0)
        self.assertIn("wktask-t1.service active running", self.text)
        self.assertIn("wkbuild-t1-1.service active running", self.text)
        self.assertIn("leader: b9", self.text)

    def test_gc_keeps_releases_a_run_record_or_a_live_unit_names(self):
        self.blue()
        os.environ["SW_DEPLOY_KEEP"] = "1"
        self.addCleanup(os.environ.pop, "SW_DEPLOY_KEEP", None)
        olds = []
        for i in range(4):
            sha = f"{i:x}" * 40
            self.builder(SRC["repo"], sha, home=self.p.home)
            olds.append(sha[:12])
        os.makedirs(self.p.runs)
        with open(os.path.join(self.p.runs, "t9.run.json"), "w") as fh:
            json.dump({"release": olds[0]}, fh)
        self.w.units = ["wkbuild-t8-1.service"]
        self.w.unit_exec["wkbuild-t8-1.service"] = f"path=/x/releases/{olds[1]}/worker/bin/wkrun"
        self.assertEqual(self.deploy(), 0, self.text)
        left = sorted(os.listdir(release.releases_dir(self.p.home)))
        for keep in (olds[0], olds[1], SRC["A"][:12], SRC["B"][:12]):
            self.assertIn(keep, left)
        self.assertNotIn(olds[2], left)
        self.assertNotIn(olds[3], left)


class Bootstrap(Base):
    def pre_b9(self):
        self.w.pre_b9 = True
        self.w.procs[3000] = 77
        self.w.main, self.w.active = 3000, "active"
        self.w.write(self.p.status, {"pid": 3000, "proc_start": 77, "harness_commit": SRC["A"]})

    def test_bootstrap_refuses_while_a_dispatcher_runs_and_prints_the_drain(self):
        self.pre_b9()
        rc = self.run_tool("--bootstrap", SRC["B"], "--repo", SRC["repo"], "--skip-tests", "--execute", "--yes")
        self.assertEqual(rc, 1)
        self.assertIn("systemctl --user stop signal-worker", self.text)
        self.assertEqual(self.w.signals, [])
        self.assertIn(3000, self.w.procs)

    def test_stop_old_waits_for_an_empty_tasks_running(self):
        self.pre_b9()
        os.makedirs(self.p.running)
        open(os.path.join(self.p.running, "t1.json"), "w").close()
        rc = self.run_tool("--bootstrap", SRC["B"], "--repo", SRC["repo"], "--skip-tests", "--execute", "--yes",
                           "--stop-old")
        self.assertEqual(rc, 1)
        self.assertNotIn(["systemctl", "stop", "signal-worker"], self.w.calls)
        self.assertIn(3000, self.w.procs)

    def test_bootstrap_after_the_drain_installs_and_starts_the_unit(self):
        self.pre_b9()
        self.host.systemctl("stop", "signal-worker")         # the owner's drain
        self.w.pre_b9 = False
        os.remove(self.p.unit_file)
        rc = self.run_tool("--bootstrap", SRC["B"], "--repo", SRC["repo"], "--skip-tests", "--execute", "--yes",
                           "--probation", "10")
        self.assertEqual(rc, 0, self.text)
        self.assertEqual(release.current(self.p.home), SRC["B"][:12])
        self.assertTrue(os.path.isfile(self.p.unit_file))
        self.assertTrue(os.path.isfile(os.path.join(self.p.home, "bin", "dispatcher")))
        self.assertIn(["systemctl", "daemon-reload"], self.w.calls)
        self.assertEqual(self.w.leader()["epoch"], 1)
        self.assertEqual([s for s in self.w.signals], [])
        self.assertEqual(self.deploys()[-1]["kind"], "bootstrap")
        self.assertIn("relaunch needed (the session's hooks move to current/)", self.text)
        start = os.path.join(self.dir, "bin", "signal-agent-start")     # B9.9: SIGNAL_AGENT_BIN_DIR, never ~/bin
        with open(start) as fh:
            body = fh.read()
        self.assertIn(release.START_MARKER, body.splitlines())
        self.assertIn(os.path.join(self.p.home, "current", "session", "launch.sh"), body)

    def test_bootstrap_refuses_a_non_fast_forward_of_the_deployed_commit(self):
        self.w.write(self.p.status, {"pid": 3000, "proc_start": 77, "harness_commit": SRC["B"]})
        rc = self.run_tool("--bootstrap", SRC["C"], "--repo", SRC["repo"], "--skip-tests")
        self.assertEqual(rc, 1)
        self.assertIn("does not fast-forward the deployed", self.text)

    def test_bootstrap_dry_run_writes_nothing(self):
        os.remove(self.p.unit_file)
        before = self.snapshot()
        rc = self.run_tool("--bootstrap", SRC["B"], "--repo", SRC["repo"], "--skip-tests")
        self.assertEqual(rc, 0, self.text)
        self.assertEqual(self.snapshot(), before)


class Requests(Base):
    """B9.10: the supervisor's deploy unit (--run-request) and the owner's side (file_request)."""

    def job(self, **kw):
        path = os.path.join(self.p.state, "deploy-requests", "R20261201120000-abcdef.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            json.dump(dict({"id": "R20261201120000-abcdef", "route": "user", "kind": "deploy", "sha": SRC["B"],
                            "repo": SRC["repo"], "skip_tests": True}, **kw), fh)
        return path

    def result(self, path):
        return workerdeploy.read_json(path[:-5] + ".result.json")

    def test_run_request_dry_runs_then_executes_and_records_the_route(self):
        self.blue()
        os.environ["SW_DEPLOY_PROBATION"] = "30"
        self.addCleanup(os.environ.pop, "SW_DEPLOY_PROBATION", None)
        path = self.job()
        rc = self.run_tool("--run-request", path)
        self.assertEqual(rc, 0, self.text)
        self.assertIn("dry run: nothing flipped", self.text)
        self.assertEqual(self.result(path)["result"], "ok")
        self.assertEqual(self.w.leader()["release"], SRC["B"][:12])
        self.assertEqual(self.deploys()[-1]["via"], "owner")

    def test_run_request_stops_when_the_dry_run_refuses(self):
        self.blue()
        self.w.check_ok = False
        path = self.job()
        self.run_tool("--run-request", path)
        self.assertEqual(self.result(path)["result"], "dry-run-refused")
        self.assertFalse(self.w.signals)
        self.assertEqual(self.w.leader()["release"], SRC["A"][:12])

    def test_bot_job_runs_from_bot_and_refuses_a_prompt_change(self):
        self.blue()
        self.prompts[SRC["B"][:12]] = "a new prompt\n"
        path = self.job(route="bot", skip_tests=True)
        self.run_tool("--run-request", path)
        self.assertEqual(self.result(path)["result"], "dry-run-refused")
        self.assertIn("bot deploy may not change the first prompt", self.text)
        self.assertNotIn("skipped (--skip-tests)", self.text, "a bot deploy never skips the tests")

    def test_from_bot_refuses_non_ff_and_skip_tests_at_parse(self):
        for extra in (["--allow-non-ff"], ["--skip-tests"], ["--rollback"]):
            with self.assertRaises(SystemExit):
                workerdeploy.parse([SRC["B"], "--from-bot"] + extra if extra != ["--rollback"] else
                                ["--rollback", "--from-bot"])

    def test_another_user_files_a_request_and_follows_it(self):
        d = os.path.join(self.dir, "requests")
        os.makedirs(d)
        os.environ["SW_DEPLOY_REQUESTS"] = d
        self.addCleanup(os.environ.pop, "SW_DEPLOY_REQUESTS", None)
        a = workerdeploy.parse(["local/x"])
        out = []
        self.assertEqual(workerdeploy.file_request(a, out.append), 0)
        self.assertFalse(os.listdir(d), "without --execute nothing is filed")
        a = workerdeploy.parse(["local/x", "--execute"])
        t = [0.0]

        def sleep(s):
            t[0] += s
            rid = [n for n in os.listdir(d) if n.endswith(".json")][0][:-5]
            with open(os.path.join(d, rid + ".log"), "a") as fh:
                fh.write("[1/12] ok\n")
            with open(os.path.join(d, rid + ".result.json"), "w") as fh:
                json.dump({"final": True, "decision": "done", "why": "deploy ok"}, fh)
        rc = workerdeploy.file_request(a, out.append, clock=lambda: T0 + t[0], sleep=sleep)
        self.assertEqual(rc, 0, out)
        self.assertIn("[1/12] ok", out)
        req = [n for n in os.listdir(d) if n.endswith(".json") and not n.endswith(".result.json")]
        with open(os.path.join(d, req[0])) as fh:
            self.assertEqual(json.load(fh)["ref"], "local/x")


class SessionFingerprint(Base):
    """B9.9 step 8: the running session's fingerprint against the new release's `launch.sh --fingerprint`."""

    def test_unchanged_fingerprint_needs_no_relaunch(self):
        self.blue()
        self.assertEqual(self.deploy(), 0, self.text)
        self.assertIn("[8/12] session fingerprint and first prompt ok: no relaunch (fingerprint unchanged)", self.text)
        self.assertIs(self.deploys()[-1]["relaunch"], False)
        self.assertIn("no relaunch.", self.events()[-1]["text"])
        self.assertTrue(any(c[:1] == ["bash"] and c[1] == os.path.join(self.p.rel(SRC["B"][:12]), "session",
                                                                        "launch.sh") and c[2] == "--fingerprint"
                            for c in self.w.calls))

    def test_changed_settings_need_a_relaunch(self):
        self.blue()
        self.w.settings[SRC["B"][:12]] = "s1"
        self.assertEqual(self.deploy(), 0, self.text)
        self.assertIn("relaunch needed (settings changed)", self.text)
        self.assertIs(self.deploys()[-1]["relaunch"], True)
        self.assertIn("session relaunch needed", self.events()[-1]["text"])

    def test_status_json_session_comes_first(self):
        self.blue()
        os.remove(self.p.session_fp)
        st = workerdeploy.read_json(self.p.status)
        st["session"] = {"fingerprint": "f" * 64, "pid": 5, "launched_at": "x", "release": SRC["A"][:12]}
        self.w.write(self.p.status, st)
        self.assertEqual(self.run_tool(SRC["B"], "--repo", SRC["repo"], "--skip-tests"), 0, self.text)
        self.assertIn("relaunch needed (fingerprint changed)", self.text)

    def test_unknown_live_fingerprint_is_reported_as_unknown(self):
        self.blue()
        os.remove(self.p.session_fp)
        self.assertEqual(self.deploy(), 0, self.text)
        self.assertIn("relaunch need unknown (no fingerprint of the running session)", self.text)
        self.assertIsNone(self.deploys()[-1]["relaunch"])

    def bot(self):
        return self.run_tool(SRC["B"], "--repo", SRC["repo"], "--from-bot", "--via", "bot")

    def test_from_bot_refuses_a_relaunch_an_unknown_and_an_unapproved_prompt(self):
        self.blue()
        self.assertEqual(self.bot(), 0, self.text)                       # same fingerprint, approved: fine
        self.w.settings[SRC["B"][:12]] = "s1"                             # relaunch needed
        self.assertEqual(self.bot(), 1)
        self.assertIn("bot deploy may not change the first prompt or need a session relaunch", self.text)
        self.w.settings.clear()
        os.remove(self.p.session_fp)                                       # unknown
        self.assertEqual(self.bot(), 1)
        self.assertIn("relaunch need unknown", self.text)
        self.session_launched(SRC["A"][:12])
        self.w.unapproved.add(SRC["B"][:12])                               # same fingerprint, prompt not pinned
        self.assertEqual(self.bot(), 1)
        self.assertIn("first prompt not approved", self.text)
        self.assertFalse(any(c[0] == "interactive" for c in self.w.calls), "the bot path never approves")
        self.assertEqual(self.w.signals, [])

    def test_unapproved_prompt_without_a_terminal_refuses_before_the_flip(self):
        self.blue()
        self.w.unapproved.add(SRC["B"][:12])
        self.assertEqual(self.deploy(), 1)
        self.assertIn("no terminal to approve it on", self.text)
        self.assertIn("--approve-prompt --keep-previous", self.text)
        self.assertEqual(self.w.signals, [])
        self.assertEqual(release.current(self.p.home), SRC["A"][:12])

    def test_unapproved_prompt_on_a_terminal_is_approved_before_the_flip(self):
        self.blue()
        self.w.tty = True
        self.w.unapproved.add(SRC["B"][:12])
        self.assertEqual(self.deploy(), 0, self.text)
        launch = os.path.join(self.p.rel(SRC["B"][:12]), "session", "launch.sh")
        self.assertIn(["interactive", "bash", launch, "--approve-prompt", "--keep-previous"], self.w.calls)
        self.assertIn("approved now", self.text)
        self.assertEqual(release.current(self.p.home), SRC["B"][:12])

    def test_a_declined_approval_changes_nothing(self):
        self.blue()
        self.w.tty, self.w.approve = True, False
        self.w.unapproved.add(SRC["B"][:12])
        self.assertEqual(self.deploy(), 1)
        self.assertIn("the new first prompt was not approved", self.text)
        self.assertEqual(self.w.signals, [])
        self.assertEqual(release.current(self.p.home), SRC["A"][:12])

    def test_a_rollback_only_warns_about_an_unapproved_prompt(self):
        self.blue()
        self.assertEqual(self.deploy(), 0, self.text)
        self.w.unapproved.add(SRC["A"][:12])
        self.assertEqual(self.run_tool("--rollback", "--execute", "--yes", "--probation", "30"), 0, self.text)
        self.assertIn("not approved: approve it before the next launch", self.text)
        self.assertEqual(release.current(self.p.home), SRC["A"][:12])


class Relaunch(Base):
    """B9.9 `worker-deploy --relaunch`: RELAUNCH event, a bounded wait for relaunch-ready, a printed restart step."""

    def setUp(self):
        super().setUp()
        os.environ.update(SW_RELAUNCH_READY_SECONDS="60", SW_RELAUNCH_POLL_SECONDS="5", SW_RELAUNCH_FP_SECONDS="60")
        self.blue()
        self.w.settings[SRC["A"][:12]] = "s1"           # current's fingerprint is no longer the running session's
        self.ready = os.path.join(self.p.data, "relaunch-ready")

    def write_ready(self):
        os.makedirs(self.p.data, exist_ok=True)
        with open(self.ready, "w") as fh:
            fh.write("handoff updated\n")

    def test_dry_run_writes_nothing(self):
        before = self.snapshot()
        self.assertEqual(self.run_tool("--relaunch"), 0, self.text)
        self.assertIn("dry run: --execute writes a RELAUNCH event", self.text)
        self.assertEqual(self.snapshot(), before)

    def test_ready_file_then_the_restart_step_is_printed_never_run(self):
        self.w.at(20, self.write_ready)
        calls = len(self.w.calls)
        self.assertEqual(self.run_tool("--relaunch", "--execute"), 0, self.text)
        ev = self.events()[-1]
        self.assertTrue(ev["text"].startswith("RELAUNCH:"), ev)
        self.assertIn("Update HANDOFF.md, then write " + self.ready, ev["text"])
        self.assertIn("the session is ready", self.text)
        self.assertIn("`kill -TERM 999`", self.text)
        self.assertIn("`signal-agent-start`", self.text)
        self.assertEqual(self.w.signals, [])
        self.assertFalse([c for c in self.w.calls[calls:] if c[0] in ("systemctl", "interactive")])
        self.assertLess(self.w.t, 60)

    def test_a_stale_ready_file_does_not_count_and_the_wait_is_bounded(self):
        self.write_ready()                                # from an earlier relaunch
        t0 = self.w.t
        self.assertEqual(self.run_tool("--relaunch", "--execute", "--ready-timeout", "30"), 1)
        self.assertIn("keeps running on its old settings", self.text)
        self.assertGreaterEqual(self.w.t - t0, 30)
        self.assertLess(self.w.t - t0, 40)
        self.assertFalse(os.path.exists(self.ready))

    def test_wait_fingerprint_sees_the_new_launch(self):
        self.w.at(10, self.write_ready)
        self.w.at(30, lambda: self.session_launched(SRC["A"][:12], pid=1234))
        self.assertEqual(self.run_tool("--relaunch", "--execute", "--wait-fingerprint"), 0, self.text)
        self.assertIn("relaunched: pid 1234", self.text)
        self.assertIn("fingerprint matches the current release", self.text)

    def test_wait_fingerprint_is_bounded(self):
        self.w.at(10, self.write_ready)
        self.assertEqual(self.run_tool("--relaunch", "--execute", "--wait-fingerprint"), 1)
        self.assertIn("no new launch after 60 s", self.text)

    def test_nothing_to_do_when_the_session_already_matches(self):
        self.w.settings.clear()
        self.assertEqual(self.run_tool("--relaunch", "--execute"), 0, self.text)
        self.assertIn("no relaunch needed", self.text)
        self.assertEqual(self.events(), [])

    def test_relaunch_is_owner_only_and_not_for_the_bot(self):
        with self.assertRaises(SystemExit):
            workerdeploy.parse(["--relaunch", "--from-bot"])
        out = []
        self.assertEqual(workerdeploy.file_request(workerdeploy.parse(["--relaunch", "--execute"]), out.append),
                         workerdeploy.USAGE)


class Realpath(unittest.TestCase):
    def test_entry_script_runs_the_tool_isolated(self):
        with open(os.path.join(REPO, "worker-deploy")) as fh:
            body = fh.read()
        self.assertIn("umask 002", body)
        self.assertIn('-I "$(cd "$(dirname "$0")" && pwd -P)/tools/workerdeploy.py"', body)


if __name__ == "__main__":
    unittest.main()
