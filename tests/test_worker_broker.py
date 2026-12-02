"""The build broker (worker/broker.py) and wk-build (worker/bin/wk-build): request validation,
another task's request, a dirty tree, an unreachable builder (exit 69), timeouts, the atomic
read-only result, the first-time clone on the builder, and wk-build's exit code passthrough.
The builder is never contacted: `ssh` and `bun` (remote-check) are fakes that log their calls."""
import json, os, shutil, stat, subprocess, sys, tempfile, threading, time, unittest

from common import REPO, fake_systemd, stop_fake_units

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(REPO, "worker"))
import broker  # noqa: E402

WK_BUILD = os.path.join(REPO, "worker", "bin", "wk-build")
TID = "T20261126120000-abc123"
BRANCH = f"worker/{TID}-verify"

FAKE_SSH = """#!/usr/bin/env python3
import json, os, sys
d = @DIR@
with open(os.path.join(d, "ssh-calls"), "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
code = int(open(os.path.join(d, "ssh-code")).read()) if os.path.exists(os.path.join(d, "ssh-code")) else 0
if code == 0 and "if [ -d" in sys.argv[-1]:
    print("cloned" if os.path.exists(os.path.join(d, "fresh")) else "present")
if os.path.exists(os.path.join(d, "ssh-stderr")):
    sys.stderr.write(open(os.path.join(d, "ssh-stderr")).read())
sys.exit(code)
"""

FAKE_BUN = """#!/usr/bin/env python3
# A stand-in for `bun remote-check/src/cli.ts ...`: logs argv, cwd and the git config env.
import json, os, sys, time
d = @DIR@
env = {k: v for k, v in os.environ.items() if k.startswith("GIT_CONFIG_")}
with open(os.path.join(d, "bun-calls"), "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "env": env}) + "\\n")
if os.path.exists(os.path.join(d, "unreachable")):
    sys.stderr.write("remote-check: builder unreachable (h) - it is not always on\\n")
    sys.exit(1)
if os.path.exists(os.path.join(d, "sleep")):
    time.sleep(30)
code = int(open(os.path.join(d, "code")).read()) if os.path.exists(os.path.join(d, "code")) else 0
sys.stderr.write("remote-check: started RUN-1 on h (log ~/runs/RUN-1.log)\\n")
print("line one\\nline two\\n[RUN-1] exit=%d" % code)
sys.exit(code)
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sga-broker-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.genv = dict(os.environ, HOME=self.home, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="T",
                         GIT_AUTHOR_EMAIL="t@x", GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@x")
        for k in [k for k in self.genv if k.startswith("GIT_CONFIG_") and k != "GIT_CONFIG_NOSYSTEM"]:
            self.genv.pop(k)
        self.main = os.path.join(self.tmp, "wallet")
        self.git("init", "-q", "-b", "main", self.main)
        self.write(os.path.join(self.main, "README.md"), "wallet\n")
        self.git("-C", self.main, "add", "README.md")
        self.git("-C", self.main, "commit", "-q", "-m", "initial")
        self.git("-C", self.main, "remote", "add", "origin", "git@github.com:acme/wallet.git")
        self.wt = os.path.join(self.tmp, "wt")
        self.git("-C", self.main, "worktree", "add", "-q", "-b", BRANCH, self.wt)
        self.fakes = os.path.join(self.tmp, "fakes")
        os.makedirs(self.fakes)
        self.ssh = self.fake("ssh", FAKE_SSH)
        self.bun = self.fake("bun", FAKE_BUN)
        self.reqdir = os.path.join(self.tmp, "builds", TID)
        self.resdir = os.path.join(self.tmp, "ro", "tasks", TID, "builds")
        os.makedirs(self.reqdir)
        os.makedirs(self.resdir)
        self.unit_dir = os.path.join(self.tmp, "state", "builds", TID)   # B9.4: host-only unit records
        self.systemd = fake_systemd(self.tmp)                 # each build is a (fake) wkbuild unit
        saved = {k: os.environ.get(k) for k in self.systemd}
        os.environ.update(self.systemd)
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in saved.items()])
        self.addCleanup(stop_fake_units, self.systemd["SW_FAKE_SYSTEMD_DIR"])
        self.events = []

    def write(self, p, text):
        with open(p, "w") as fh:
            fh.write(text)

    def git(self, *args):
        r = subprocess.run(["git", *args], env=self.genv, capture_output=True, text=True, timeout=60)
        if r.returncode:
            raise AssertionError(f"git {args}: {r.stderr}")
        return r.stdout.strip()

    def fake(self, name, src):
        p = os.path.join(self.fakes, name)
        self.write(p, src.replace("@DIR@", repr(self.fakes)))
        os.chmod(p, 0o755)
        return p

    def flag(self, name, text=""):
        self.write(os.path.join(self.fakes, name), text)

    def calls(self, name):
        p = os.path.join(self.fakes, name)
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def head(self):
        return self.git("-C", self.wt, "rev-parse", "HEAD")

    def make(self, host="builder-host", deadline_s=4 * 3600, cls=broker.Broker):
        def git(*args, cwd=None, check=False):
            return subprocess.run(["git", "-C", cwd or self.main, *args], env=self.genv, capture_output=True,
                                  text=True, timeout=60)
        return cls(TID, "wallet", self.main, self.wt, BRANCH, host, self.reqdir, self.resdir,
                   time.monotonic() + deadline_s, git, lambda ev, **kw: self.events.append(dict(kw, event=ev)),
                   bun=self.bun, remote_check="/x/remote-check/src/cli.ts", ssh=self.ssh, poll=0.05,
                   base_env=self.genv, unit_dir=self.unit_dir)

    def request(self, fn=1, **over):
        r = {"task": TID, "n": fn, "head": self.head(), "branch": BRANCH, "preset": "check", "wait_min": 30}
        r.update(over)
        for k in [k for k, v in r.items() if v is None]:
            r.pop(k)
        self.write(os.path.join(self.reqdir, f"{fn}.json"), json.dumps(r))
        return r

    def result(self, n=1):
        with open(os.path.join(self.resdir, f"{n}.json")) as fh:
            return json.load(fh)

    def handle(self, b=None, n=1):
        b = b or self.make()
        b.scan()
        return self.result(n)


class Requests(Base):
    def test_preset_runs_remote_check_from_the_worktree(self):
        self.request(mem_gib=6, jobs=4)
        r = self.handle()
        self.assertEqual((r["status"], r["exit"], r["run_id"]), ("passed", 0, "RUN-1"))
        self.assertEqual(r["sha"], self.head())
        self.assertIn("line two", r["tail"])
        [call] = self.calls("bun-calls")
        a = call["argv"]
        self.assertEqual(a[:3], ["/x/remote-check/src/cli.ts", "run", BRANCH])
        for k, v in (("--preset", "check"), ("--host", "builder-host"), ("--remote-repo", "work/wallet"),
                     ("--remote-name", "wk-builder"), ("--max-wait-min", "30"), ("--mem-gib", "6"), ("--jobs", "4")):
            self.assertEqual(a[a.index(k) + 1], v, k)
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.wt))
        env = call["env"]
        pairs = {env[f"GIT_CONFIG_KEY_{i}"] + "=" + env[f"GIT_CONFIG_VALUE_{i}"]
                 for i in range(int(env["GIT_CONFIG_COUNT"]))}
        self.assertIn("remote.wk-builder.url=builder-host:work/wallet", pairs)
        self.assertIn("safe.directory=" + self.main, pairs)
        # The owner's .git/config never gains the builder remote.
        with open(os.path.join(self.main, ".git", "config")) as fh:
            self.assertNotIn("wk-builder", fh.read())
        self.assertEqual([e["event"] for e in self.events], ["build-unit-started", "build"])
        self.assertEqual(self.events[-1]["run_id"], "RUN-1")

    def test_result_is_atomic_and_read_only(self):
        self.request()
        self.handle()
        p = os.path.join(self.resdir, "1.json")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o444)
        self.assertEqual(sorted(os.listdir(self.resdir)), ["1.json"])     # no temp file left

    def test_check_exit_code_is_passed_through(self):
        self.flag("code", "3")
        self.request(preset=None, check="yarn install --immutable && yarn test")
        r = self.handle()
        self.assertEqual((r["status"], r["exit"]), ("failed", 3))
        a = self.calls("bun-calls")[0]["argv"]
        self.assertEqual(a[a.index("--check") + 1], "yarn install --immutable && yarn test")

    def test_invalid_requests_are_refused(self):
        long = "x" * (broker.CHECK_MAX + 1)
        cases = [({"preset": "rm-rf"}, "unknown preset"), ({"preset": None, "check": long}, "check must be"),
                 ({"check": "ls"}, "exactly one"), ({"preset": None}, "exactly one"),
                 ({"extra": 1}, "unexpected fields"), ({"wait_min": 999}, "wait_min"), ({"jobs": 0}, "jobs"),
                 ({"jobs": 2.5}, "jobs"), ({"mem_gib": -1}, "mem_gib"), ({"n": 7}, "does not match"),
                 ({"head": "HEAD"}, "head must be"), ({"branch": "main"}, "not the task branch")]
        for n, (over, why) in enumerate(cases, 1):
            with self.subTest(over=over):
                self.request(fn=n, **over)
                b = self.make()
                b.scan()
                r = self.result(n)
                self.assertEqual((r["status"], r["exit"]), ("refused", 65))
                self.assertIn(why, r["message"])
        self.assertEqual(self.calls("bun-calls"), [])
        self.assertEqual(self.calls("ssh-calls"), [])

    def test_not_json_and_symlink_are_refused(self):
        self.write(os.path.join(self.reqdir, "1.json"), "{not json")
        target = os.path.join(self.tmp, "elsewhere.json")
        self.write(target, "{}")
        os.symlink(target, os.path.join(self.reqdir, "2.json"))
        b = self.make()
        b.scan()
        self.assertIn("not valid JSON", self.result(1)["message"])
        self.assertEqual(self.result(2)["status"], "refused")

    def test_another_tasks_request_is_refused(self):
        self.request(task="T20261126130000-def456")
        r = self.handle()
        self.assertEqual((r["status"], r["exit"]), ("refused", 65))
        self.assertIn("another task", r["message"])
        self.assertEqual(self.calls("bun-calls"), [])

    def test_dirty_tree_builds_the_committed_head(self):
        # 2026-11-28: a clean export of HEAD; untracked and uncommitted files never refuse a run (was exit 65)
        self.write(os.path.join(self.wt, "new-file.txt"), "uncommitted\n")
        self.write(os.path.join(self.wt, "README.md"), "edited, not committed\n")
        self.request()
        r = self.handle()
        self.assertEqual((r["status"], r["exit"]), ("passed", 0))
        self.assertEqual(r["sha"], self.head())
        self.assertIn("left out 1 uncommitted and 1 untracked", r["left_out"])
        self.assertEqual(len(self.calls("bun-calls")), 1)

    def test_sandbox_placeholders_are_not_dirty_but_content_is(self):
        for f in (".bashrc", ".mcp.json", ".gitconfig"):
            self.write(os.path.join(self.wt, f), "")
        os.makedirs(os.path.join(self.wt, ".claude", "commands"))
        self.write(os.path.join(self.wt, ".claude", "settings.json"), "")
        self.request()
        self.assertEqual(self.handle()["status"], "passed")
        self.assertNotIn("left_out", self.result())
        self.write(os.path.join(self.wt, ".bashrc"), "echo real\n")       # real content is a change, left out
        self.request(fn=2)
        r = self.handle(n=2)
        self.assertEqual(r["status"], "passed")
        self.assertIn("1 untracked", r["left_out"])

    def test_head_moved_and_other_branch_are_refused(self):
        self.request()
        self.write(os.path.join(self.wt, "README.md"), "changed\n")
        self.git("-C", self.wt, "commit", "-qam", "later")
        r = self.handle()
        self.assertIn("HEAD moved", r["message"])
        self.git("-C", self.wt, "switch", "-q", "-c", "worker/other")
        self.request(fn=2, branch="worker/other")
        b = self.make()
        b.done.add(1)
        b.scan()
        self.assertIn("not on the task branch", self.result(2)["message"])

    def test_unreachable_builder_exits_69_without_running(self):
        self.flag("ssh-code", "255")
        self.request()
        t0 = time.monotonic()
        r = self.handle()
        self.assertLess(time.monotonic() - t0, 10)
        self.assertEqual((r["status"], r["exit"]), ("unreachable", 69))
        self.assertIn("wk-heavy", r["message"])
        self.assertEqual(self.calls("bun-calls"), [])
        [probe] = self.calls("ssh-calls")
        self.assertEqual(probe[-2:], ["builder-host", "true"])
        self.assertIn("BatchMode=yes", probe)

    def test_ssh_failure_names_ssh_own_error_not_builder_wake(self):
        # Item 4: a host key failure (the builder moved to a new IP) was reported as "unreachable (no
        # worker.builder_wake configured)". The message now carries ssh's own error line, and no wake is tried.
        self.flag("ssh-code", "255")
        self.flag("ssh-stderr", "@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
                                "@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\n"
                                "The fingerprint for the ED25519 key sent by the remote host is\n"
                                "SHA256:AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdefg.\n"
                                "Host key verification failed.\n")
        self.request()
        b = self.make()
        b.wake = {"mac": "02:00:00:00:00:01", "wait_seconds": 60, "poll_seconds": 15}
        b.wake_sleep = lambda s: self.fail("no wake wait on an ssh failure")
        r = self.handle(b)
        self.assertEqual((r["status"], r["exit"]), ("unreachable", 69))   # still the local fallback
        self.assertIn("ssh exited 255: Host key verification failed.", r["message"])
        self.assertIn("wk-heavy", r["message"])
        self.assertNotIn("builder_wake", r["message"])
        self.assertNotIn("not always on", r["message"])
        self.assertNotIn("SHA256:AbCd", json.dumps(r))
        self.assertEqual(len(self.calls("ssh-calls")), 1)                   # one probe, no wake
        self.assertFalse([e for e in self.events if e["event"].startswith("builder-wake")])

    def test_connect_timeout_mentions_builder_wake_and_ssh_line(self):
        self.flag("ssh-code", "255")
        self.flag("ssh-stderr", "ssh: connect to host builder-host port 22: Connection timed out\n")
        self.request()
        r = self.handle()
        self.assertEqual((r["status"], r["exit"]), ("unreachable", 69))
        self.assertIn("no worker.builder_wake configured", r["message"])
        self.assertIn("ssh said: ssh: connect to host builder-host port 22: Connection timed out", r["message"])
        self.assertEqual(len(self.calls("ssh-calls")), 1)                   # probed once, not twice

    def test_unreachable_reported_by_remote_check_is_69(self):
        self.flag("unreachable")
        self.request()
        self.assertEqual(self.handle()["exit"], 69)

    def test_no_builder_configured_is_69(self):
        self.request()
        r = self.handle(self.make(host=None))
        self.assertEqual((r["status"], r["exit"]), ("unreachable", 69))
        self.assertEqual(self.calls("ssh-calls"), [])

    def test_first_time_clone_on_the_builder(self):
        self.flag("fresh")
        self.request()
        self.assertEqual(self.handle()["status"], "passed")
        cmd = self.calls("ssh-calls")[1][-1]
        self.assertIn("git clone --quiet -- https://github.com/acme/wallet.git", cmd)   # ssh origin -> https
        self.assertIn("work/wallet", cmd)
        self.assertEqual([e["event"] for e in self.events], ["builder-clone", "build-unit-started", "build"])

    def test_existing_clone_is_not_recloned(self):
        self.request()
        self.handle()
        self.assertEqual([e["event"] for e in self.events], ["build-unit-started", "build"])

    def test_remote_check_timeout_is_124(self):
        class Quick(broker.Broker):
            def time_limit(self, wait):
                return 1
        self.flag("sleep")
        self.request()
        t0 = time.monotonic()
        r = self.handle(self.make(cls=Quick))
        self.assertLess(time.monotonic() - t0, 15)
        self.assertEqual((r["status"], r["exit"]), ("timeout", 124))

    def test_too_little_task_time_left_is_refused(self):
        self.request()
        r = self.handle(self.make(deadline_s=60))
        self.assertEqual(r["status"], "refused")
        self.assertIn("time", r["message"])

    def test_wait_is_bounded_by_the_task(self):
        self.request(wait_min=200)
        self.handle(self.make(deadline_s=30 * 60))
        a = self.calls("bun-calls")[0]["argv"]
        self.assertLessEqual(float(a[a.index("--max-wait-min") + 1]), 28)

    def test_thread_handles_each_request_once_and_stops(self):
        b = self.make()
        b.start()
        self.request()
        for _ in range(200):
            if os.path.exists(os.path.join(self.resdir, "1.json")):
                break
            time.sleep(0.05)
        time.sleep(0.2)
        b.stop()
        self.assertFalse(b.is_alive())
        self.assertEqual(len(self.calls("bun-calls")), 1)
        self.assertEqual([r["n"] for r in b.results], [1])

    def test_stop_kills_a_running_build(self):
        self.flag("sleep")
        b = self.make()
        b.start()
        self.request()
        for _ in range(200):
            if self.calls("bun-calls"):
                break
            time.sleep(0.05)
        t0 = time.monotonic()
        b.stop()
        self.assertLess(time.monotonic() - t0, 10)
        self.assertEqual(self.result()["exit"], 124)


class WkBuild(Base):
    """wk-build, the sandbox side, with a stand-in dispatcher answering in the results dir."""

    def run_wk(self, *args, answer=None, extra=None):
        env = dict(self.genv, WK_TASK_ID=TID, WK_BUILD_REQUESTS=self.reqdir, WK_BUILD_RESULTS=self.resdir,
                   WK_BUILDER="builder-host", WK_BUILD_POLL_SECONDS="0.05", WK_BUILD_SLACK_SECONDS="0",
                   PYTHONDONTWRITEBYTECODE="1")
        env.update(extra or {})
        stop = threading.Event()

        def dispatcher():
            while not stop.is_set():
                p = os.path.join(self.reqdir, "1.json")
                if os.path.exists(p) and answer is not None:
                    with open(p) as fh:
                        self.seen = json.load(fh)
                    broker.write_result(self.resdir, 1, answer)
                    return
                time.sleep(0.02)
        t = threading.Thread(target=dispatcher)
        t.start()
        try:
            return subprocess.run([sys.executable, "-B", WK_BUILD, *args], cwd=self.wt, env=env,
                                  capture_output=True, text=True, timeout=60)
        finally:
            stop.set()
            t.join()

    def test_exit_code_and_tail_pass_through(self):
        r = self.run_wk("--preset", "clippy", "--jobs", "2",
                        answer={"status": "failed", "exit": 7, "tail": "error[E0308]: mismatched types",
                                "run_id": "RUN-9", "sha": self.head()})
        self.assertEqual(r.returncode, 7, r.stderr)
        self.assertIn("mismatched types", r.stdout)
        self.assertIn("run=RUN-9", r.stdout)
        self.assertEqual(self.seen["task"], TID)
        self.assertEqual(self.seen["preset"], "clippy")
        self.assertEqual(self.seen["jobs"], 2)
        self.assertEqual(self.seen["head"], self.head())
        self.assertEqual(self.seen["branch"], BRANCH)
        self.assertEqual(os.listdir(self.reqdir), ["1.json"])            # no temp file left

    def test_unreachable_is_69(self):
        r = self.run_wk("--check", "cargo test", answer={"status": "unreachable", "exit": 69,
                                                         "message": "builder unreachable; use wk-heavy"})
        self.assertEqual(r.returncode, 69)
        self.assertIn("wk-heavy", r.stderr)

    def test_no_builder_is_69_without_a_request(self):
        r = self.run_wk("--preset", "check", extra={"WK_BUILDER": "none"})
        self.assertEqual(r.returncode, 69)
        self.assertEqual(os.listdir(self.reqdir), [])

    def test_dirty_tree_is_not_refused_locally(self):
        self.write(os.path.join(self.wt, "x.txt"), "x\n")
        r = self.run_wk("--preset", "check", answer={"status": "passed", "exit": 0, "sha": self.head(),
                                                     "left_out": "left out 0 uncommitted and 1 untracked path(s)"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("not part of the build", r.stderr)
        self.assertIn("1 untracked", r.stderr)
        self.assertEqual(self.seen["head"], self.head())

    def test_sandbox_placeholders_do_not_count_locally(self):
        self.write(os.path.join(self.wt, ".zshrc"), "")
        os.makedirs(os.path.join(self.wt, ".vscode"))
        r = self.run_wk("--preset", "check", "--wait-min", "0.01")
        self.assertEqual(r.returncode, 124, r.stderr)       # the request went out; nobody answered
        self.assertEqual(len(os.listdir(self.reqdir)), 1)
        self.assertNotIn("not part of the build", r.stderr)
        self.write(os.path.join(self.wt, ".profile"), "x\n")
        r = self.run_wk("--preset", "check", "--wait-min", "0.01")
        self.assertEqual(r.returncode, 124)
        self.assertIn("not part of the build", r.stderr)

    def test_no_answer_times_out_with_124(self):
        r = self.run_wk("--preset", "check", "--wait-min", "0.01")
        self.assertEqual(r.returncode, 124)
        self.assertIn("not verified", r.stderr)

    def test_usage_errors(self):
        for args in ([], ["--preset", "check", "--check", "ls"], ["--preset", "nope"], ["--check", "x" * 2001],
                     ["--preset", "check", "--wait-min", "500"]):
            with self.subTest(args=args):
                self.assertEqual(self.run_wk(*args).returncode, 2)

    def test_outside_a_task(self):
        r = subprocess.run([sys.executable, "-B", WK_BUILD, "--preset", "check"], cwd=self.wt,
                           env={k: v for k, v in self.genv.items() if not k.startswith("WK_")},
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)

    def test_end_to_end_with_the_broker(self):
        """wk-build and a real Broker thread together: request, remote-check, result, exit code."""
        self.flag("code", "4")
        b = self.make()
        b.start()
        try:
            r = self.run_wk("--preset", "cargo")
        finally:
            b.stop()
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertIn("[RUN-1] exit=4", r.stdout)


if __name__ == "__main__":
    unittest.main()
