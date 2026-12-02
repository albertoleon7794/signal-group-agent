"""The 2026-11-28 harness housekeeping: the builder's clean export of HEAD, waking the builder (then
the local fallback), the lockfile patch, the per-task TMPDIR, the one retry and the one resume,
CI re-runs (at most two per head sha), merged-branch cleanup and new-dependency flagging.
Nothing here touches the real builder, GitHub, network or state: ssh, bun, gh and claude are fakes,
and every directory is a temp dir."""
import importlib.util, json, os, shutil, socket, subprocess, sys, tempfile, time, unittest

from common import REPO, OWNER, direct_msg
from worker_common import WorkerHome
from test_worker_broker import Base as BrokerBase, BRANCH, TID

sys.path.insert(0, os.path.join(REPO, "worker"))
sys.path.insert(0, os.path.join(REPO, "scripts"))
import broker  # noqa: E402
import housekeep  # noqa: E402
import wake  # noqa: E402
import workercfg  # noqa: E402

FAKE_SSH_WAKE = """#!/usr/bin/env python3
# ssh that fails the first N probes (file "down", a count), and answers `git diff` with "patch".
import json, os, sys
d = @DIR@
with open(os.path.join(d, "ssh-calls"), "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
down = os.path.join(d, "down")
if os.path.exists(down):
    n = int(open(down).read() or 0)
    if n != 0:
        open(down, "w").write(str(n - 1))
        sys.exit(255)
cmd = sys.argv[-1]
if "git diff" in cmd and os.path.exists(os.path.join(d, "patch")):
    sys.stdout.write(open(os.path.join(d, "patch")).read())
elif "if [ -d" in cmd:
    print("present")
sys.exit(0)
"""


def run_git(*args, cwd=None, env=None):
    r = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise AssertionError(f"git {args}: {r.stderr}")
    return r.stdout.strip()


class CleanExport(BrokerBase):
    def test_build_is_the_committed_head_which_git_archive_exports_without_untracked_files(self):
        self.write(os.path.join(self.wt, "sandbox-scratch.txt"), "untracked\n")
        os.makedirs(os.path.join(self.wt, "tmpdir"))
        self.write(os.path.join(self.wt, "tmpdir", "x.log"), "untracked\n")
        self.request()
        r = self.handle()
        self.assertEqual((r["status"], r["exit"]), ("passed", 0))
        self.assertEqual(r["sha"], self.head())
        self.assertEqual(self.calls("bun-calls")[0]["argv"][2], BRANCH)   # remote-check pushes the branch commit
        listing = self.git("-C", self.wt, "archive", "--format=tar", "HEAD")
        names = subprocess.run(["git", "-C", self.wt, "archive", "--format=tar", "HEAD"], env=self.genv,
                               capture_output=True, timeout=60).stdout
        import tarfile, io
        files = tarfile.open(fileobj=io.BytesIO(names)).getnames()
        self.assertIn("README.md", files)
        self.assertNotIn("sandbox-scratch.txt", files)
        self.assertNotIn("tmpdir/x.log", files)
        tree = self.git("-C", self.wt, "ls-tree", "-r", "--name-only", r["sha"]).split("\n")
        self.assertEqual(sorted(tree), sorted(files))                      # the build's tree == git archive HEAD
        self.assertIn("2 untracked", r["left_out"])
        del listing


class Wake(BrokerBase):
    def setUp(self):
        super().setUp()
        self.ssh = self.fake("ssh", FAKE_SSH_WAKE)

    def make_w(self, cfg):
        b = self.make()
        b.ssh, b.wake, b.wake_sleep = self.ssh, cfg, lambda s: None
        return b

    def test_wake_then_build(self):
        self.flag("down", "1")                                           # off at the first probe
        sent = []
        b = self.make_w({"command": ["/bin/true"], "wait_seconds": 30, "poll_seconds": 1})
        orig = wake.send_wake
        wake.send_wake = lambda cfg, **kw: (sent.append(cfg) or (True, "wake command /bin/true"))
        try:
            self.request()
            r = self.handle(b)
        finally:
            wake.send_wake = orig
        self.assertEqual((r["status"], r["exit"]), ("passed", 0))
        self.assertEqual(len(sent), 1)
        self.assertIn("woken", r["wake"])
        self.assertIn("builder-wake", [e["event"] for e in self.events])

    def test_still_off_after_the_wake_falls_back_with_69(self):
        self.flag("down", "-1")                                          # never answers
        b = self.make_w({"wait_seconds": 0.2, "poll_seconds": 0.05})       # wait only, bounded
        b.wake_sleep = time.sleep
        self.request()
        t0 = time.monotonic()
        r = self.handle(b)
        self.assertLess(time.monotonic() - t0, 20)
        self.assertEqual((r["status"], r["exit"]), ("unreachable", 69))
        self.assertIn("wk-heavy", r["message"])                         # the local fallback stays
        self.assertEqual(self.calls("bun-calls"), [])

    def test_no_wake_config_probes_once(self):
        self.flag("down", "-1")
        b = self.make_w(None)
        self.request()
        r = self.handle(b)
        self.assertEqual(r["exit"], 69)
        self.assertEqual(len(self.calls("ssh-calls")), 1)

    def test_wake_and_wait_is_bounded_and_counts_probes(self):
        clock = [0.0]
        probes = []

        def probe():
            probes.append(clock[0])
            return False
        up, note = wake.wake_and_wait(probe, {"wait_seconds": 60, "poll_seconds": 15}, sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                                      clock=lambda: clock[0])
        self.assertFalse(up)
        self.assertEqual(len(probes), 5)                                 # the first, then 4 within 60 s
        self.assertIn("still unreachable", note)

    def test_magic_packet_and_send(self):
        pkt = wake.magic_packet("02:00:00:00:00:01")
        self.assertEqual(pkt[:6], b"\xff" * 6)
        self.assertEqual(pkt[6:], bytes.fromhex("020000000001") * 16)
        sent = []

        class Sock:
            def setsockopt(self, *a):
                sent.append(("opt", a))

            def sendto(self, data, addr):
                sent.append(("to", data, addr))

            def close(self):
                pass
        ok, how = wake.send_wake({"mac": "02:00:00:00:00:01", "broadcast": "192.168.1.255", "port": 9},
                                 sock_factory=Sock)
        self.assertTrue(ok)
        self.assertEqual(sent[-1][2], ("192.168.1.255", 9))
        self.assertIn((socket.SOL_SOCKET, socket.SO_BROADCAST, 1), [a for k, *a in sent if k == "opt"][0])

    def test_nothing_ever_suspends_the_builder(self):
        for bad in (["/usr/bin/systemctl", "suspend"], ["/usr/sbin/rtcwake", "-m", "mem"], ["/sbin/poweroff"],
                    ["/usr/bin/ssh", "builder", "sudo", "shutdown", "-h", "now"], ["/bin/sh", "-c", "pm-hibernate"],
                    ["/usr/bin/loginctl", "suspend"]):
            with self.subTest(cmd=bad):
                w, probs = wake.parse({"command": bad})
                self.assertIsNone(w)
                self.assertTrue(any("never suspends" in p for p in probs), probs)
        ok, why = wake.send_wake({"command": ["/usr/bin/systemctl", "hibernate"]}, run=lambda *a, **k: 1 / 0)
        self.assertFalse(ok)
        for f in ("broker.py", "wake.py", "dispatch.py", "housekeep.py"):
            with open(os.path.join(REPO, "worker", f)) as fh:
                src = fh.read()
            for word in ('"suspend"', "'suspend'", "systemctl suspend", '"poweroff"', "shutdown -h"):
                self.assertNotIn(word, src, f)

    def test_config(self):
        w, probs = workercfg.parse({"worker": {"repos": {}, "builder_wake": {"mac": "02:00:00:00:00:01",
                                                                            "wait_seconds": 120}}})
        self.assertEqual(probs, [])
        self.assertEqual(w["builder_wake"]["mac"], "02:00:00:00:00:01")
        for bad in ({"mac": "nope"}, {"mac": "02:00:00:00:00:01", "command": ["/bin/true"]},
                    {"wait_seconds": 5000}, {"command": ["relative"]}, {"frobnicate": 1}, "x"):
            with self.subTest(bad=bad):
                w, probs = workercfg.parse({"worker": {"repos": {}, "builder_wake": bad}})
                self.assertTrue(probs)
                self.assertIsNone(w["builder_wake"])


class LockPatch(BrokerBase):
    def setUp(self):
        super().setUp()
        self.ssh = self.fake("ssh", FAKE_SSH_WAKE)

    def test_lockfile_patch_comes_back_read_only(self):
        self.flag("patch", "diff --git a/package-lock.json b/package-lock.json\n--- a/x\n+++ b/x\n")
        b = self.make()
        b.ssh = self.ssh
        self.request(lockfile=True, preset=None, check="npm install left-pad@1.3.0")
        r = self.handle(b)
        self.assertEqual(r["status"], "passed")
        self.assertEqual(r["lock_files"], ["package-lock.json"])
        p = os.path.join(self.resdir, "1.lock.patch")
        self.assertEqual(r["lock_patch"], p)
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o444)
        diff = [c for c in self.calls("ssh-calls") if "git diff" in c[-1]][0][-1]
        self.assertIn("work/wt/worker_" + TID, diff)                         # remote-check's worktree for the branch

    def test_lockfile_must_be_true(self):
        self.request(lockfile="yes")
        self.assertEqual(self.handle()["exit"], 65)

    def test_no_patch_when_the_check_fails(self):
        self.flag("patch", "diff --git a/yarn.lock b/yarn.lock\n")
        self.flag("code", "1")
        b = self.make()
        b.ssh = self.ssh
        self.request(lockfile=True)
        r = self.handle(b)
        self.assertEqual(r["status"], "failed")
        self.assertNotIn("lock_patch", r)


def load_dispatch():
    spec = importlib.util.spec_from_file_location(f"dispatch_hk_{time.monotonic_ns()}",
                                                  os.path.join(REPO, "worker", "dispatch.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class TmpDir(WorkerHome):
    def test_tmpdir_is_writable_and_cleaned(self):
        d = load_dispatch()
        tid = "T20261128120000-abc123"
        t = d.task_tmpdir(tid)
        self.assertTrue(t.startswith(self.tmp_root))
        d.writable_check(t)
        with open(os.path.join(t, "body.md"), "w") as fh:
            fh.write("x")
        os.makedirs(os.path.join(t, "sub"))
        self.assertIn("removed", d.clean_tmpdir(t, tid))
        self.assertFalse(os.path.exists(t))
        self.assertTrue(os.path.isdir(os.path.dirname(t)))              # the shared day dir stays

    def test_cleanup_refuses_anything_but_the_tasks_own_dir(self):
        d = load_dispatch()
        tid = "T20261128120000-abc123"
        other = os.path.join(self.tmp_root, "someone-else")
        os.makedirs(other)
        self.assertIn("kept", d.clean_tmpdir(other, tid))
        self.assertTrue(os.path.isdir(other))
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, True)
        self.assertIn("kept", d.clean_tmpdir(os.path.join(outside, tid), tid))
        day = os.path.join(self.tmp_root, "dev-wkworker-20261128")
        os.makedirs(day)
        os.symlink(outside, os.path.join(day, tid))
        self.assertIn("kept", d.clean_tmpdir(os.path.join(day, tid), tid))
        self.assertTrue(os.path.isdir(outside))

    def test_unwritable_tmpdir_fails_the_check(self):
        d = load_dispatch()
        t = d.task_tmpdir("T20261128120000-abc124")
        os.chmod(t, 0o555)
        self.addCleanup(os.chmod, t, 0o755)
        if os.access(t, os.W_OK):
            self.skipTest("running as root")
        with self.assertRaises(OSError):
            d.writable_check(t)


class AllowedSigners(WorkerHome):
    def git_pairs(self):
        with open(os.path.join(self.conf, "settings.json")) as fh:
            env = json.load(fh)["env"]
        return dict((env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"])))

    def test_the_workers_key_goes_into_allowed_signers(self):
        if not shutil.which("ssh-keygen"):
            self.skipTest("no ssh-keygen")
        self.render()
        self.assertNotIn("gpg.ssh.allowedSignersFile", self.git_pairs())     # no key, no file
        key = os.path.join(self.home, ".claude-signal-worker", "signing_key")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", key], check=True,
                       capture_output=True, timeout=30)
        os.chmod(key, 0o600)
        mine = os.path.join(self.home, "my_signers")
        with open(mine, "w") as fh:
            fh.write("# dev's own\nowner@example.org namespaces=\"git\" ssh-ed25519 AAAAowner\n")
        with open(os.path.join(self.home, ".gitconfig"), "w") as fh:
            fh.write(f"[user]\n\tname = Dev User\n\temail = dev@example.org\n[gpg \"ssh\"]\n\tallowedSignersFile = {mine}\n")
        os.unlink(key + ".pub")                                       # derived with ssh-keygen -y instead
        self.render()
        p = self.git_pairs()["gpg.ssh.allowedSignersFile"]
        self.assertEqual(p, os.path.join(self.home, ".signal-worker-ro", "allowed_signers"))
        with open(p) as fh:
            text = fh.read()
        pub = subprocess.run(["ssh-keygen", "-y", "-f", key], capture_output=True, text=True).stdout.split()
        self.assertIn(f'dev@example.org namespaces="git" {pub[0]} {pub[1]}', text)
        self.assertIn("owner@example.org", text)
        self.assertNotIn("PRIVATE", text)
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o444)
        # a commit signed with that key verifies as G with exactly this file
        r = os.path.join(self.home, "sigrepo")
        env = dict(os.environ, HOME=self.home, GIT_CONFIG_NOSYSTEM="1")
        for a in (["init", "-q", r], ["-C", r, "-c", "gpg.format=ssh", "-c", f"user.signingkey={key}", "commit", "-q",
                                      "--allow-empty", "-S", "-m", "x"]):
            subprocess.run(["git", *a], env=env, check=True, capture_output=True, timeout=60)
        out = subprocess.run(["git", "-C", r, "-c", f"gpg.ssh.allowedSignersFile={p}", "log", "-1", "--format=%G?"],
                             env=env, capture_output=True, text=True, timeout=60).stdout.strip()
        self.assertEqual(out, "G")


class Classify(unittest.TestCase):
    def test_named_failures(self):
        b65 = [{"exit": 65}]
        k = housekeep.classify("done", 0, "report\nHARNESS-FAILURE: builder\n", "", b65)
        self.assertEqual(k[0], "builder")
        self.assertEqual(housekeep.classify("done", 0, "x\nHARNESS-FAILURE: builder", "", [{"exit": 69}])[0], "builder")
        self.assertEqual(housekeep.classify("failed", 1, "", "API Error: Connection error.", [])[0], "network")
        k = housekeep.classify("failed", 1, "Claude AI usage limit reached|1764400000", "", [])
        self.assertEqual(k[0], "usage_limit")
        self.assertEqual(k[2], 1764400000)

    def test_not_harness_failures(self):
        cases = [
            ("done", 0, "Tests: 3 failed. npm test exits 1.", "", []),                 # a failing test
            ("done", 0, "x\nHARNESS-FAILURE: builder", "", [{"exit": 1}]),            # the check itself failed
            ("done", 0, "x\nHARNESS-FAILURE: builder", "", []),                       # claimed, not recorded
            ("done", 0, "x\nHARNESS-FAILURE: tests", "", [{"exit": 69}]),            # not a named kind
            ("done", 0, "the API Error: Connection error in our client code is fixed\n" + "x" * 900, "", []),
            ("timeout", None, "API Error: Connection error", "", []),
            ("cancelled", None, "usage limit reached|1764400000", "", []),
            ("failed", 3, "something broke", "", [{"exit": 0}]),
        ]
        for c in cases:
            with self.subTest(c=c[:3]):
                self.assertIsNone(housekeep.classify(*c)[0])

    def test_reset_time_parsing(self):
        now = 1764374400                                       # 2025-11-29 00:00 UTC
        r = housekeep.parse_reset("5-hour limit reached ∙ resets 3pm (UTC)", now)
        self.assertEqual(r, now + 15 * 3600)
        r = housekeep.parse_reset("You've hit your limit · resets 2am (Etc/UTC)", now + 3 * 3600)
        self.assertEqual(r, now + 26 * 3600)                    # the next 2am, tomorrow
        self.assertIsNone(housekeep.parse_reset("no reset here", now))
        k = housekeep.classify("failed", 1, "", "You've hit your limit · resets 3pm (UTC)", [], now=now)
        self.assertEqual((k[0], k[2]), ("usage_limit", now + 15 * 3600))

    def test_plan(self):
        cfg = {"retry_delay_minutes": 5, "usage_resume_minutes": 60, "usage_resume_max_hours": 12}
        self.assertEqual(housekeep.plan_rerun("network", None, 1000, cfg), 1300)
        self.assertEqual(housekeep.plan_rerun("usage_limit", 5000, 1000, cfg), 5060)
        self.assertEqual(housekeep.plan_rerun("usage_limit", None, 1000, cfg), 4600)
        self.assertEqual(housekeep.plan_rerun("usage_limit", 10 ** 9, 1000, cfg), 1000 + 12 * 3600)

    def test_retry_once_and_resume_once_per_order(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        book = housekeep.RetryBook(os.path.join(d, "retries.json"))
        self.assertTrue(book.claim("T1", "network", "T1", "T2", 0)[0])
        ok, why = book.claim("T1", "builder", "T2", "T3", 0)                 # a retry of the retry: refused
        self.assertFalse(ok)
        self.assertIn("already had its one automatic retry", why)
        self.assertTrue(book.claim("T1", "usage_limit", "T2", "T4", 0)[0])   # the separate one resume
        self.assertFalse(book.claim("T1", "usage_limit", "T4", "T5", 0)[0])
        self.assertFalse(book.claim("T9", "tests", "T9", "T10", 0)[0])
        self.assertTrue(book.claim("T9", "builder", "T9", "T10", 0)[0])       # another order has its own


NET_CLAUDE = """#!/bin/sh
echo "start $(basename "$PWD")" >> @LOG@/runs
cat > /dev/null
echo "API Error: Connection error." >&2
exit 1
"""


class RetryEndToEnd(WorkerHome):
    def setUp(self):
        super().setUp()
        self.set_worker(retry={"retry_delay_minutes": 0})
        self.render()
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="Please add a CHANGELOG entry", ts=self.ts))
        with open(self.fake_claude, "w") as fh:
            fh.write(NET_CLAUDE.replace("@LOG@", self.claude_log))

    def runs(self):
        with open(os.path.join(self.claude_log, "runs")) as fh:
            return fh.read().split("\n")[:-1]

    def test_network_failure_is_retried_once_without_a_new_approval(self):
        tid = "T20261128120000-abc123"
        self.queue(self.task(self.ts, tid=tid))
        self.dispatch()                                               # the run, then the retry (delay 0)
        md = self.outcome("done", tid)
        self.assertIn("- status: failed", md)
        self.assertIn("## Automatic retry", md)
        self.assertTrue(os.path.exists(os.path.join(self.data, "tasks", "notices", tid + ".md")))
        new = [n[:-3] for n in self.tasks("done") if n.endswith(".md") and n[:-3] != tid]
        self.assertEqual(len(new), 1)
        self.assertIn(new[0], md)
        self.assertEqual(len(self.runs()), 2)
        md2 = self.outcome("done", new[0])
        self.assertIn("- retry: automatic network retry of " + tid, md2)
        self.assertIn("## No automatic retry", md2)                    # and never a second time
        self.assertEqual(os.listdir(os.path.join(self.state, "retry-queue")), [])
        self.dispatch()
        self.assertEqual(len(self.runs()), 2)
        led = [json.loads(l) for l in open(os.path.join(self.state, "ledger.jsonl")) if l.strip()]
        self.assertEqual([e for e in led if e.get("retry")][0]["of"], tid)

    def test_a_failing_test_is_not_retried(self):
        with open(self.fake_claude, "w") as fh:
            fh.write("#!/bin/sh\ncat >/dev/null\necho 'Tests: 2 failed'\nexit 0\n")
        tid = "T20261128120000-abc125"
        self.queue(self.task(self.ts, tid=tid))
        self.dispatch()
        md = self.outcome("done", tid)
        self.assertNotIn("Automatic retry", md)
        self.assertFalse(os.path.isdir(os.path.join(self.state, "retry-queue")))

    def test_retry_off_in_config(self):
        self.set_worker(retry={"enabled": False})
        self.render()
        tid = "T20261128120000-abc126"
        self.queue(self.task(self.ts, tid=tid))
        self.dispatch()
        self.assertNotIn("Automatic retry", self.outcome("done", tid))

    def test_a_scheduled_retry_can_be_cancelled(self):
        self.set_worker(retry={"retry_delay_minutes": 60})
        self.render()
        tid = "T20261128120000-abc127"
        self.queue(self.task(self.ts, tid=tid))
        self.dispatch()
        [name] = os.listdir(os.path.join(self.state, "retry-queue"))
        d = load_dispatch()
        line = d.cancel_one(name[:-5], "not now", {})
        self.assertIn("cancelled", line)
        self.assertEqual(os.listdir(os.path.join(self.state, "retry-queue")), [])


class Reruns(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.book = housekeep.RerunBook(os.path.join(d, "ci-reruns.json"))
        self.calls = []
        self.checks = [{"name": "test", "bucket": "fail", "link": "https://github.com/o/r/actions/runs/111/job/9"},
                       {"name": "lint", "bucket": "pass", "link": "https://github.com/o/r/actions/runs/222/job/8"}]

    def gh(self, token, *args):
        self.calls.append(args)
        return 0, ""

    def test_at_most_two_per_head_sha(self):
        sha = "a" * 40
        for i in range(3):
            line = housekeep.rerun_failed(self.gh, "t", "o/r", "worker/T1-x", sha, self.checks, self.book)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0], ("run", "rerun", "111", "--failed", "--repo", "o/r"))
        self.assertIn("already re-run 2 time(s)", line)
        housekeep.rerun_failed(self.gh, "t", "o/r", "worker/T1-x", "b" * 40, self.checks, self.book)
        self.assertEqual(len(self.calls), 3)                             # a new head has its own two

    def test_only_our_wk_branches_failed_runs_and_the_cap(self):
        sha = "c" * 40
        self.assertEqual(housekeep.rerun_failed(self.gh, "t", "o/r", "feat/x", sha, self.checks, self.book), "")
        passing = [dict(c, bucket="pass") for c in self.checks]
        self.assertEqual(housekeep.rerun_failed(self.gh, "t", "o/r", "worker/x", sha, passing, self.book), "")
        housekeep.rerun_failed(self.gh, "t", "o/r", "worker/x", sha, self.checks, self.book, cap=0)
        housekeep.rerun_failed(self.gh, "t", "o/r", "worker/x", sha, self.checks, self.book, cap=99)
        housekeep.rerun_failed(self.gh, "t", "o/r", "worker/x", sha, self.checks, self.book, cap=99)
        housekeep.rerun_failed(self.gh, "t", "o/r", "worker/x", sha, self.checks, self.book, cap=99)
        self.assertEqual(len(self.calls), 2)                             # the hard cap is 2 whatever the config
        self.assertEqual(workercfg.parse({"worker": {"level": "upkeep", "repos": {}, "ci_rerun_max": 3}})[0]["ci_rerun_max"], 2)


class Cleanup(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.env = dict(os.environ, HOME=self.d, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@x",
                        GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@x")
        for k in [k for k in self.env if k.startswith("GIT_CONFIG_") and k != "GIT_CONFIG_NOSYSTEM"]:
            self.env.pop(k)
        self.origin = os.path.join(self.d, "origin.git")
        run_git("init", "-q", "--bare", "-b", "main", self.origin, env=self.env)
        self.main = os.path.join(self.d, "wallet")
        run_git("init", "-q", "-b", "main", self.main, env=self.env)
        self.commit("README.md", "x\n")
        run_git("-C", self.main, "remote", "add", "origin", self.origin, env=self.env)
        run_git("-C", self.main, "push", "-q", "origin", "main", env=self.env)
        self.root = os.path.join(self.d, "work_dir", ".wk-worktrees", "wallet")
        os.makedirs(self.root)
        self.prs = {}

    def commit(self, f, text, cwd=None):
        cwd = cwd or self.main
        with open(os.path.join(cwd, f), "w") as fh:
            fh.write(text)
        run_git("-C", cwd, "add", f, env=self.env)
        run_git("-C", cwd, "commit", "-q", "-m", f, env=self.env)
        return run_git("-C", cwd, "rev-parse", "HEAD", env=self.env)

    def branch(self, name, merge=True, worktree=True):
        """A worker/ branch with one commit, pushed; merged into main on origin when `merge`."""
        wt = os.path.join(self.root, name.split("/")[-1])
        run_git("-C", self.main, "worktree", "add", "-q", "-b", name, wt, "main", env=self.env)
        sha = self.commit(name.replace("/", "_") + ".txt", "work\n", cwd=wt)
        run_git("-C", wt, "push", "-q", "origin", name, env=self.env)
        if merge:
            run_git("-C", self.main, "fetch", "-q", "origin", env=self.env)
            run_git("-C", self.main, "merge", "-q", "--no-ff", "-m", "merge", sha, env=self.env)
            run_git("-C", self.main, "push", "-q", "origin", "main", env=self.env)
        if not worktree:
            run_git("-C", self.main, "worktree", "remove", wt, env=self.env)
        return sha, wt

    def git(self, *args, cwd=None, check=False, token=None, timeout=60):
        return subprocess.run(["git", "-C", cwd or self.main, *args], env=self.env, capture_output=True, text=True,
                              timeout=timeout)

    def gh_json(self, *args):
        head = args[args.index("--head") + 1]
        return self.prs.get(head, [])

    def pr(self, branch, state, cross=False):
        self.prs[branch] = [{"number": 5, "state": state, "baseRefName": "main", "headRefName": branch,
                             "headRefOid": "x", "isCrossRepository": cross}]

    def run_cleanup(self, active=()):
        return housekeep.cleanup_repo(self.main, "o/wallet", self.git, self.gh_json, None, self.root,
                                      active_branches=active, remote_url="origin")

    def exists(self, ref, repo=None):
        return self.git("rev-parse", "--verify", "--quiet", ref, cwd=repo or self.main).returncode == 0

    def test_merged_and_on_the_base_is_deleted_local_and_remote(self):
        b = "worker/T1-done"
        sha, wt = self.branch(b)
        self.pr(b, "MERGED")
        notes = self.run_cleanup()
        self.assertTrue(any("deleted" in n for n in notes), notes)
        self.assertFalse(self.exists("refs/heads/" + b))
        self.assertFalse(self.exists("refs/heads/" + b, self.origin))
        self.assertFalse(os.path.exists(wt))
        self.assertTrue(self.exists(sha))                               # the commit is on main, nothing lost

    def test_refused_unless_merged_and_reachable(self):
        cases = []
        b1 = "worker/T2-open"
        self.branch(b1)
        self.pr(b1, "OPEN")
        cases.append(b1)
        b2 = "worker/T3-closed"
        self.branch(b2, merge=False)
        self.pr(b2, "CLOSED")
        cases.append(b2)
        b3 = "worker/T4-squashed"                                           # merged on GitHub, head not on the base
        self.branch(b3, merge=False)
        self.pr(b3, "MERGED")
        cases.append(b3)
        b4 = "worker/T5-nopr"
        self.branch(b4)
        cases.append(b4)
        b5 = "worker/T6-running"
        self.branch(b5)
        self.pr(b5, "MERGED")
        cases.append(b5)
        b6 = "worker/T7-dirty"
        _, wt6 = self.branch(b6)
        self.pr(b6, "MERGED")
        with open(os.path.join(wt6, "notes.txt"), "w") as fh:
            fh.write("unsaved\n")
        cases.append(b6)
        b7 = "worker/T8-moved"                                              # pushed again after the merge
        _, wt7 = self.branch(b7)
        self.pr(b7, "MERGED")
        self.commit("later.txt", "more\n", cwd=wt7)
        cases.append(b7)
        notes = self.run_cleanup(active={b5})
        self.assertFalse(any("deleted" in n for n in notes), notes)
        for b in cases:
            with self.subTest(b=b):
                self.assertTrue(self.exists("refs/heads/" + b))
                self.assertTrue(self.exists("refs/heads/" + b, self.origin))
        self.assertTrue(os.path.exists(os.path.join(wt6, "notes.txt")))

    def test_worktree_outside_the_workers_root_is_never_removed(self):
        b = "worker/T9-elsewhere"
        sha, _ = self.branch(b, worktree=False)
        own = os.path.join(self.d, "owners-checkout")
        run_git("-C", self.main, "worktree", "add", "-q", own, b, env=self.env)
        self.pr(b, "MERGED")
        self.run_cleanup()
        self.assertTrue(os.path.isdir(own))
        self.assertTrue(self.exists("refs/heads/" + b))

    def test_fork_branch_keeps_the_remote(self):
        b = "worker/T10-fork"
        self.branch(b)
        self.pr(b, "MERGED", cross=True)
        self.run_cleanup()
        self.assertFalse(self.exists("refs/heads/" + b))
        self.assertTrue(self.exists("refs/heads/" + b, self.origin))     # not our remote to delete

    def test_stale_worker_worktree_records_are_pruned(self):
        b = "worker/T11-gone"
        _, wt = self.branch(b, merge=False)
        shutil.rmtree(wt)
        notes = self.run_cleanup()
        self.assertIn("pruned 1 stale worker worktree record(s)", notes)
        self.assertNotIn(wt, self.git("worktree", "list").stdout)
        self.assertTrue(self.exists("refs/heads/" + b))                 # its branch is not merged: kept


class Dependencies(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.env = dict(os.environ, HOME=self.d, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@x",
                        GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@x")
        run_git("init", "-q", "-b", "main", self.d + "/r", env=self.env)
        self.r = self.d + "/r"

    def put(self, files):
        for f, text in files.items():
            os.makedirs(os.path.dirname(os.path.join(self.r, f)) or self.r, exist_ok=True)
            with open(os.path.join(self.r, f), "w") as fh:
                fh.write(text)
        run_git("-C", self.r, "add", "-A", env=self.env)
        run_git("-C", self.r, "commit", "-q", "-m", "c", env=self.env)
        return run_git("-C", self.r, "rev-parse", "HEAD", env=self.env)

    def git(self, *a):
        return subprocess.run(["git", "-C", self.r, *a], env=self.env, capture_output=True, text=True)

    def test_new_packages_are_flagged_as_assumptions(self):
        base = self.put({"package.json": json.dumps({"dependencies": {"react": "1"}}),
                         "Cargo.toml": "[package]\nname='x'\n[dependencies]\nserde = '1'\n",
                         "requirements.txt": "requests==2\n", "go.mod": "module x\nrequire (\n\tgolang.org/x/a v1\n)\n"})
        head = self.put({"package.json": json.dumps({"dependencies": {"react": "2", "left-pad": "1"},
                                                     "devDependencies": {"jest": "29"}}),
                         "Cargo.toml": "[package]\nname='x'\n[dependencies]\nserde = '1'\ntokio = '1'\n",
                         "requirements.txt": "requests==2\nhttpx>=0.27\n",
                         "go.mod": "module x\nrequire (\n\tgolang.org/x/a v1\n\tgithub.com/b/c v2\n)\n",
                         "package-lock.json": "{}", "src/a.js": "x"})
        rep = housekeep.dependency_report(self.git, base, head)
        new = {n for _, n in rep["new"]}
        expect = {"left-pad", "jest", "httpx", "github.com/b/c"} | ({"tokio"} if housekeep.tomllib else set())
        self.assertEqual(new, expect)
        self.assertNotIn("react", new)                                   # an upgrade is not a new package
        self.assertEqual(rep["locks"], ["package-lock.json"])
        text = housekeep.dependency_text(rep, [])
        self.assertIn("ASSUMPTION for the owner", text)
        self.assertIn("`left-pad`", text)
        self.assertIn("treat them as unverified", text)
        self.assertIn("brought lockfiles back", housekeep.dependency_text(rep, [{"lock_patch": "/x"}]))

    def test_no_dependency_change_no_section(self):
        base = self.put({"a.txt": "1"})
        head = self.put({"a.txt": "2"})
        rep = housekeep.dependency_report(self.git, base, head)
        self.assertEqual(rep["files"], [])
        self.assertEqual(housekeep.dependency_text(rep), "")


class Config(unittest.TestCase):
    def test_defaults_and_bad_values(self):
        w, probs = workercfg.parse({"worker": {"level": "upkeep", "repos": {}}})
        self.assertEqual(probs, [])
        self.assertEqual((w["ci_rerun_max"], w["cleanup_merged"], w["builder_wake"], w["retry"]["enabled"]),
                         (2, True, None, True))
        for bad in ({"retry": {"enabled": "yes"}}, {"retry": {"x": 1}}, {"retry": {"retry_delay_minutes": -1}},
                    {"ci_rerun_max": -1}, {"cleanup_merged": 1}, {"retry": []}):
            with self.subTest(bad=bad):
                self.assertTrue(workercfg.parse({"worker": dict(bad, level="upkeep", repos={})})[1])


if __name__ == "__main__":
    unittest.main()
