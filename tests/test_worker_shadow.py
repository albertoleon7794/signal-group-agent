"""B9.7 (blue/green design): dispatch.py --check and --shadow.

--check reports whether a release can run here and returns before dispatch.lock. --shadow copies the live
state and runs one pass on the copy, with every dir under the copy, every tool a stub, and an audit hook that
refuses any write outside the copy, any signal and any process but a stub. The tests prove the live state, the
live leader.json and a live process named by a run record are untouched, and that terminate and every other
signal are impossible under the shadow guard. No test reaches a real user manager."""
import fcntl, json, os, signal, subprocess, sys, textwrap, time, unittest

from common import OWNER, direct_msg, stop_fake_units
from worker_common import REPO, WorkerHome

sys.path.insert(0, os.path.join(REPO, "worker"))
import runrec  # noqa: E402
import shadow  # noqa: E402

DISPATCH = os.path.join(REPO, "worker", "dispatch.py")
TID = "T20261130160000-5ad0a1"
IN_PANE = "0::/user.slice/user-1001.slice/user@1001.service/app.slice/herdr.service\n"


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
    except OSError:
        return False


def snapshot(*roots):
    out = {}
    for r in roots:
        for d, _dirs, files in os.walk(r):
            for f in files:
                p = os.path.join(d, f)
                try:
                    st = os.lstat(p)
                    with open(p, "rb") as fh:
                        out[p] = (st.st_mtime_ns, fh.read())
                except OSError:
                    pass
    return out


class Guarded(unittest.TestCase):
    """The audit hook, in a child process of its own (a hook cannot be removed)."""

    def test_guard_refuses_writes_signals_and_programs_outside_the_copy(self):
        import tempfile
        base = tempfile.mkdtemp(prefix="shadow-guard-")
        root, outside = os.path.join(base, "root"), os.path.join(base, "live")
        os.makedirs(os.path.join(root, "stubs"))
        os.makedirs(outside)
        shadow.write_stubs(root)
        victim = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(lambda: (victim.kill(), victim.wait()))
        script = textwrap.dedent(f"""
            import json, os, signal, subprocess, sys
            sys.path.insert(0, {os.path.join(REPO, 'worker')!r})
            import shadow, taskunit, runrec
            g = shadow.Guard({root!r}).install()
            out = {{}}
            def tryit(name, fn):
                try:
                    fn(); out[name] = "done"
                except PermissionError:
                    out[name] = "refused"
            tryit("write-outside", lambda: open(os.path.join({outside!r}, "x"), "w").write("x"))
            tryit("os-open-outside", lambda: os.open(os.path.join({outside!r}, "y"), os.O_WRONLY | os.O_CREAT))
            tryit("write-inside", lambda: open(os.path.join({root!r}, "x"), "w").write("x"))
            tryit("read-outside", lambda: open({DISPATCH!r}).read(10))
            tryit("replace-into-outside", lambda: os.replace(os.path.join({root!r}, "x"), os.path.join({outside!r}, "z")))
            tryit("mkdir-outside", lambda: os.mkdir(os.path.join({outside!r}, "d")))
            tryit("kill", lambda: os.kill({victim.pid}, signal.SIGTERM))
            tryit("killpg", lambda: os.killpg({victim.pid}, signal.SIGKILL))
            tryit("kill-self-0", lambda: os.kill(os.getpid(), 0))
            tryit("program", lambda: subprocess.run(["true"]))
            tryit("program-abs", lambda: subprocess.run(["/bin/sh", "-c", "touch {outside}/sh"]))
            tryit("stub", lambda: subprocess.run([os.path.join({root!r}, "stubs", "systemctl"), "--user", "kill", "x"]))
            tryit("system", lambda: os.system("touch {outside}/system"))
            # Handle.terminate's own fallback: systemctl kill fails (the real tool is refused), then os.killpg
            h = taskunit.Handle("{TID}", "wktask-{TID}", {root!r}, pid={victim.pid},
                                start=runrec.proc_start_time({victim.pid}))
            tryit("terminate", lambda: out.__setitem__("terminate-result", h.terminate(signal.SIGKILL)))
            out["refused"] = len(g.refused)
            print(json.dumps(out))
        """)
        r = subprocess.run([sys.executable, "-I", "-B", "-c", script], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        for k in ("write-outside", "os-open-outside", "replace-into-outside", "mkdir-outside", "kill", "killpg",
                  "kill-self-0", "program", "program-abs", "system"):
            self.assertEqual(out[k], "refused", k)
        for k in ("write-inside", "read-outside", "stub"):
            self.assertEqual(out[k], "done", k)
        self.assertIs(out["terminate-result"], False)
        self.assertTrue(alive(victim.pid))
        self.assertEqual(os.listdir(outside), [])
        with open(os.path.join(root, "stub-calls.jsonl")) as fh:
            self.assertEqual(json.loads(fh.readline())["argv"], ["--user", "kill", "x"])

    def test_check_env_wants_every_dir_under_the_copy_and_every_tool_a_stub(self):
        import tempfile
        root = tempfile.mkdtemp(prefix="shadow-env-")
        os.makedirs(os.path.join(root, "stubs"))
        shadow.write_stubs(root)
        ok = shadow.check_env(root, {"SW_STATE_DIR": os.path.join(root, "state")},
                              {"SW_SYSTEMCTL": os.path.join(root, "stubs", "systemctl")})
        self.assertEqual(ok, [])
        bad = shadow.check_env(root, {"SW_STATE_DIR": os.path.expanduser("~/.local/state/signal-worker")},
                               {"SW_SYSTEMCTL": "systemctl", "SW_SSH": "/usr/bin/ssh"})
        self.assertEqual(len(bad), 3, bad)

    def test_prepare_refuses_an_overlap_or_a_full_dir(self):
        import tempfile
        live = tempfile.mkdtemp(prefix="shadow-live-")
        os.makedirs(os.path.join(live, "state"))
        with self.assertRaises(shadow.ShadowError):
            shadow.prepare(os.path.join(live, "state", "copy"), {"state": os.path.join(live, "state")})
        full = tempfile.mkdtemp(prefix="shadow-full-")
        open(os.path.join(full, "x"), "w").close()
        with self.assertRaises(shadow.ShadowError):
            shadow.prepare(full, {"state": os.path.join(live, "state")})


class CheckAndShadow(WorkerHome):
    def setUp(self):
        super().setUp()
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="fix the docs", ts=self.ts))
        self.fake = self.systemd["SW_FAKE_SYSTEMD_DIR"]
        self.addCleanup(stop_fake_units, self.fake)
        self.render()

    def run_dispatch(self, *args, env=None):
        return subprocess.run([sys.executable, "-B", DISPATCH, *args], env=env or self.env, capture_output=True,
                              text=True, timeout=180)

    def in_pane(self):
        p = os.path.join(self.dir, "cgroup")
        with open(p, "w") as fh:
            fh.write(IN_PANE)
        env = dict(self.env, SW_CGROUP_FILE=p)
        env.pop("SW_ALLOW_FOREGROUND", None)
        return env

    # ------------------------------------------------------------------ --check

    def test_check_passes_writes_nothing_and_takes_no_lock(self):
        os.makedirs(self.state, exist_ok=True)
        lock = open(os.path.join(self.state, "dispatch.lock"), "w")      # a live leader holds the lock
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(lock.close)
        before = snapshot(self.state, self.data, self.home)
        r = self.run_dispatch("--check", env=self.in_pane())             # outside the unit, too
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rep = json.loads(r.stdout)
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(rep["problems"], [])
        self.assertIn("status", rep["ranges"]["files"])
        self.assertEqual(snapshot(self.state, self.data, self.home), before)

    def test_check_fails_on_an_unreadable_state_version_and_a_bad_config(self):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "status.json"), "w") as fh:
            json.dump({"_schema": 99, "state": "running"}, fh)
        bad = os.path.join(self.dir, "candidate.json")
        with open(bad, "w") as fh:
            fh.write("{not json")
        r = self.run_dispatch("--check", "--config", bad)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        rep = json.loads(r.stdout)
        self.assertFalse(rep["ok"])
        text = "\n".join(rep["problems"])
        self.assertIn("status is version 99", text)
        self.assertIn("config: cannot read", text)

    # ------------------------------------------------------------------ --shadow

    def live_run(self):
        """A task the live leader runs: tasks/running, a run record naming a real live process (a sleep in its
        own session), leader.json at epoch 3. The shadow must not adopt, recover, stop or signal any of it."""
        victim = subprocess.Popen(["sleep", "120"], start_new_session=True)
        self.addCleanup(lambda: (victim.kill(), victim.wait()))
        running = os.path.join(self.data, "tasks", "running")
        os.makedirs(running, exist_ok=True)
        with open(os.path.join(running, TID + ".json"), "w") as fh:
            json.dump(self.task(self.ts, tid=TID), fh)
        os.makedirs(os.path.join(self.state, "runs"), exist_ok=True)
        unit = {"tid": TID, "unit": "wktask-" + TID, "pid": victim.pid, "start": runrec.proc_start_time(victim.pid),
                "runtime_max": 3600, "stream": "", "exit": ""}
        runrec.save_run(self.state, TID, {"unit": unit, "owner_epoch": 3, "started_wall": time.time(),
                                          "ctx": {"job": {}, "task": self.task(self.ts, tid=TID)}})
        for _ in range(3):
            runrec.take_leadership(self.state, "aaaaaaaaaaaa", pid=os.getpid())
        return victim

    def test_shadow_leaves_live_state_leader_and_processes_alone(self):
        victim = self.live_run()
        self.queue(self.task(self.ts, tid="T20261130160001-5ad0b2"))
        with open(runrec.leader_path(self.state)) as fh:
            leader_before = fh.read()
        before = snapshot(self.state, self.data, self.home)
        dest = os.path.join(os.path.dirname(self.dir), "shadow-copy")
        r = self.run_dispatch("--shadow", dest, env=self.in_pane())       # bypasses outside_unit()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout)
        self.assertTrue(out["ok"], out)
        self.assertIsNone(out["error"])
        # live: unchanged, the lock never taken, the process alive, no unit touched, no gh call
        self.assertEqual(snapshot(self.state, self.data, self.home), before)
        with open(runrec.leader_path(self.state)) as fh:
            self.assertEqual(fh.read(), leader_before)
        self.assertTrue(alive(victim.pid))
        self.assertFalse(os.path.exists(os.path.join(self.state, "dispatch.lock")))
        self.assertEqual(self.gh_calls(), [])
        self.assertFalse(os.path.exists(os.path.join(self.fake, "units")) and os.listdir(os.path.join(self.fake, "units")))
        # the copy: no leader written (epoch 3 as copied), no adoption, no recovery
        self.assertEqual(runrec.read_leader(os.path.join(dest, "state"))["epoch"], 3)
        for e in ("leader", "adopted", "orphan-worker-killed", "recovered"):
            self.assertNotIn(e, out["events"])
        self.assertTrue(os.path.exists(os.path.join(dest, "data", "tasks", "running", TID + ".json")))
        # the queued task was taken up: what it tried went to the stubs or was refused, never out
        tools = {c["tool"] for c in out["stub_calls"]}
        self.assertTrue(tools, out)
        self.assertTrue(tools <= set(shadow.STUBS), tools)
        self.assertFalse(any(x["event"] in ("os.kill", "os.killpg") for x in out["refused"]), out["refused"])
        self.assertTrue(shadow.actions(out))

    def test_shadow_fails_on_a_state_version_it_cannot_read(self):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "flow.json"), "w") as fh:
            json.dump({"_schema": 42}, fh)
        r = self.run_dispatch("--shadow", os.path.join(os.path.dirname(self.dir), "shadow-copy"))
        self.assertNotEqual(r.returncode, 0)
        out = json.loads(r.stdout)
        self.assertFalse(out["ok"])
        self.assertIn("state-version-refused", out["error"])

    def test_the_shadow_pass_refuses_to_run_against_live_dirs(self):
        dest = os.path.join(os.path.dirname(self.dir), "bare-root")
        os.makedirs(os.path.join(dest, "stubs"))
        shadow.write_stubs(dest)
        env = dict(self.env, SW_SHADOW_ROOT=dest, SW_SYSTEMCTL=os.path.join(dest, "stubs", "systemctl"))
        before = snapshot(self.state, self.data)
        r = self.run_dispatch("--shadow-pass", env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("is not under the shadow dir", r.stdout)
        self.assertEqual(snapshot(self.state, self.data), before)


if __name__ == "__main__":
    unittest.main()
