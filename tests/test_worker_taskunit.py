"""B9.1 (blue/green design, step B9.1): worker tasks as transient user units under a stable runner.

- wkrun (worker/bin/wkrun): prompt file in, stdout to the stream file, stderr to the err file, the
  exit status to exit.json (atomically), SIGTERM forwarded and recorded, the env file read and deleted.
- taskunit: `systemd-run --user --unit wktask-<id>` with CollectMode=inactive-or-failed and the
  RuntimeMaxSec backstop (timeout + 15 min, D-BG10); no secret on the command line; a refusal
  raises LaunchError and leaves nothing behind.
- usermgr: the bounded user-manager health check (state, failed-unit count, a frozen manager), its
  cache and its CLI (for worker-deploy, B9.8).
- tasklog.follow: the dispatcher follows the stream file (whole lines, the offset, resume).
- dispatch: a sick manager leaves the task queued; a unit that cannot start is a failed run, never a
  child process instead; the raw stream is gone after the run, exit.json stays.

All of it against the fakes in tests/fixtures/fake-systemd (common.fake_systemd): never a real manager."""
import json, os, signal, subprocess, sys, threading, time, unittest

from common import REPO, OWNER, AgentHome, direct_msg
from test_worker_dispatch import load_dispatch
from worker_common import WorkerHome

sys.path.insert(0, os.path.join(REPO, "worker"))
sys.path.insert(0, os.path.join(REPO, "worker", "hooks"))
import tasklog  # noqa: E402
import taskunit  # noqa: E402
import usermgr  # noqa: E402

WKRUN = os.path.join(REPO, "worker", "bin", "wkrun")
TID = "T20261130120000-b9b9b9"
FAKE_TOKEN = "ghp_" + "Fake0Token1For2Tests3Only4Abcdefgh"      # an obviously fake token shape


def wait_for(pred, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def rd(p):
    with open(p) as fh:
        return fh.read()


class Wkrun(AgentHome):
    def setUp(self):
        super().setUp()
        self.runs = os.path.join(self.dir, "runs")
        os.makedirs(self.runs)
        self.f = taskunit.paths(self.runs, TID)
        with open(self.f["prompt"], "w") as fh:
            fh.write("the prompt\n")

    def wkrun(self, *cmd, env=None, wait=True):
        if env is not None:
            with open(os.open(self.f["env"], os.O_WRONLY | os.O_CREAT, 0o600), "w") as fh:
                json.dump(env, fh)
        argv = [sys.executable, "-I", WKRUN, "--out", self.f["stream"], "--err", self.f["err"], "--exit",
                self.f["exit"], "--prompt", self.f["prompt"], "--cwd", self.dir] + (
                    ["--env-file", self.f["env"]] if env is not None else []) + ["--", *cmd]
        p = subprocess.Popen(argv)
        if wait:
            p.wait(timeout=30)
        return p

    def exit_rec(self):
        with open(self.f["exit"]) as fh:
            return json.load(fh)

    def test_prompt_in_stream_out_exit_record(self):
        p = self.wkrun("sh", "-c", 'cat; echo "{\\"type\\": \\"x\\"}"; echo oops >&2; pwd; echo "$ONLY"',
                       env={"PATH": os.environ["PATH"], "ONLY": "from-the-env-file"})
        self.assertEqual(p.returncode, 0)
        out = rd(self.f["stream"]).splitlines()
        self.assertEqual(out[:2], ["the prompt", '{"type": "x"}'])
        self.assertEqual(out[2], os.path.realpath(self.dir))
        self.assertEqual(out[3], "from-the-env-file")
        self.assertEqual(rd(self.f["err"]).strip(), "oops")
        rec = self.exit_rec()
        self.assertEqual((rec["code"], rec["signal"], rec["received"], rec["error"]), (0, None, None, None))
        self.assertIsInstance(rec["pid"], int)
        self.assertFalse(os.path.exists(self.f["env"]))              # read, then deleted at once
        self.assertEqual(os.stat(self.f["exit"]).st_mode & 0o777, 0o640)

    def test_env_file_is_the_whole_environment(self):
        os.environ["SW_LEAK_CHECK"] = "1"
        self.wkrun("sh", "-c", "env", env={"PATH": "/usr/bin:/bin"})
        names = {l.split("=", 1)[0] for l in rd(self.f["stream"]).splitlines() if "=" in l}
        self.assertNotIn("SW_LEAK_CHECK", names)

    def test_exit_code_is_kept(self):
        p = self.wkrun("sh", "-c", "exit 3")
        self.assertEqual(p.returncode, 3)
        self.assertEqual(self.exit_rec()["code"], 3)

    def test_sigterm_is_forwarded_and_recorded(self):
        p = self.wkrun("sh", "-c", "echo up; exec sleep 30", wait=False)
        self.assertTrue(wait_for(lambda: os.path.exists(self.f["stream"]) and "up" in rd(self.f["stream"])))
        p.send_signal(signal.SIGTERM)                 # what systemd sends at RuntimeMaxSec, or systemctl kill
        p.wait(timeout=15)
        rec = self.exit_rec()
        self.assertEqual((rec["code"], rec["signal"], rec["received"]), (None, "SIGTERM", "SIGTERM"))
        self.assertEqual(p.returncode, 128 + signal.SIGTERM)

    def test_a_command_that_cannot_run(self):
        p = self.wkrun(os.path.join(self.dir, "no-such-binary"))
        self.assertEqual(p.returncode, 127)
        rec = self.exit_rec()
        self.assertEqual(rec["code"], 127)
        self.assertTrue(rec["error"])

    def test_the_stream_is_appended_not_truncated(self):
        with open(self.f["stream"], "w") as fh:          # B9.2 may restart a follower at an offset
            fh.write("earlier\n")
        self.wkrun("sh", "-c", "echo later")
        self.assertEqual(rd(self.f["stream"]), "earlier\nlater\n")


class Units(AgentHome):
    def setUp(self):
        super().setUp()
        self.runs = os.path.join(self.dir, "runs")
        self.fake = self.systemd["SW_FAKE_SYSTEMD_DIR"]

    def calls(self, tool=None):
        p = os.path.join(self.fake, "calls")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [c for c in map(json.loads, fh) if tool is None or c["tool"] == tool]

    def launch(self, script, timeout_s=60, env=None):
        return taskunit.launch(TID, ["sh", "-c", script], self.dir, env or {"PATH": os.environ["PATH"]},
                               "the prompt\n", self.runs, timeout_s)

    def test_unit_properties(self):
        h = self.launch("cat", timeout_s=3600, env={"PATH": os.environ["PATH"], "GH_TOKEN": FAKE_TOKEN})
        rec = h.wait(15)
        self.assertEqual(rec["code"], 0)
        self.assertEqual(rd(h.files["stream"]), "the prompt\n")
        (call,) = self.calls("systemd-run")
        args = call["args"]
        self.assertIn("--user", args)
        self.assertIn(f"--unit=wktask-{TID}", args)
        self.assertIn("--property=CollectMode=inactive-or-failed", args)
        self.assertIn(f"--property=RuntimeMaxSec={3600 + 15 * 60}", args)   # D-BG10: timeout + 15 min
        self.assertIn("--service-type=exec", args)
        self.assertIn(f"--property=UMask={taskunit.current_umask():04o}", args)   # the dispatcher's, not 0022
        self.assertNotIn(FAKE_TOKEN, json.dumps(self.calls()))              # never on a command line
        self.assertFalse(os.path.exists(h.files["env"]))
        self.assertEqual(h.unit, f"wktask-{TID}")
        self.assertIsInstance(h.pid, int)

    def test_current_umask_is_read_not_changed(self):
        old = os.umask(0o027)
        try:
            self.assertEqual(taskunit.current_umask(), 0o027)
        finally:
            os.umask(old)

    def test_terminate_stops_the_unit(self):
        h = self.launch("echo up; exec sleep 30")
        self.assertTrue(wait_for(lambda: os.path.exists(h.files["stream"]) and "up" in rd(h.files["stream"])))
        self.assertIsNone(h.wait(0.2))                # still running
        self.assertTrue(h.alive())
        self.assertTrue(h.terminate(signal.SIGTERM))
        rec = h.wait(15)
        self.assertEqual(rec["signal"], "SIGTERM")
        self.assertIn(["kill", "--signal=SIGTERM", f"wktask-{TID}"],
                      [[a for a in c["args"] if a not in ("--user", "--no-pager")] for c in self.calls("systemctl")])

    def test_a_unit_gone_without_exit_record(self):
        h = self.launch("exec sleep 30")
        os.killpg(h.pid, signal.SIGKILL)              # wkrun killed: no exit.json
        rec = h.wait(10)
        self.assertIsNone(rec["code"])
        self.assertIn("without an exit record", rec["error"])

    def test_refused_launch_leaves_nothing(self):
        open(os.path.join(self.fake, "refuse"), "w").close()
        with self.assertRaises(taskunit.LaunchError) as cm:
            self.launch("cat")
        self.assertIn("fake refusal", str(cm.exception))
        f = taskunit.paths(self.runs, TID)
        self.assertFalse(os.path.exists(f["prompt"]))
        self.assertFalse(os.path.exists(f["env"]))

    def test_missing_systemd_run_is_a_launch_error(self):
        os.environ["SW_SYSTEMD_RUN"] = os.path.join(self.dir, "no-systemd-run")
        with self.assertRaises(taskunit.LaunchError):
            self.launch("cat")

    def test_record_round_trip(self):
        """The seam for B9.2: run.json will hold this record and rebuild the handle to adopt the unit."""
        h = self.launch("echo up; exec sleep 30")
        h2 = taskunit.Handle.from_record(json.loads(json.dumps(h.to_record())), self.runs)
        self.assertEqual((h2.unit, h2.pid, h2.start, h2.runtime_max), (h.unit, h.pid, h.start, h.runtime_max))
        self.assertTrue(h2.alive())
        h2.terminate(signal.SIGKILL)
        self.assertIsNotNone(h.wait(10))


class UserManager(AgentHome):
    def setUp(self):
        super().setUp()
        self.fake = self.systemd["SW_FAKE_SYSTEMD_DIR"]

    def knob(self, name, value):
        with open(os.path.join(self.fake, name), "w") as fh:
            fh.write(str(value))

    def test_running_and_degraded_are_healthy(self):
        self.assertTrue(usermgr.check()["ok"])
        self.knob("state", "degraded")
        self.knob("failed", 3)
        r = usermgr.check()
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["state"], r["failed"]), ("degraded", 3))

    def test_other_states_are_refused(self):
        for state in ("starting", "maintenance", "stopping"):
            self.knob("state", state)
            r = usermgr.check()
            self.assertFalse(r["ok"])
            self.assertIn(state, r["reason"])

    def test_too_many_failed_units(self):
        self.knob("state", "degraded")
        self.knob("failed", 101)
        r = usermgr.check()
        self.assertFalse(r["ok"])
        self.assertIn("101 failed units", r["reason"])
        self.assertTrue(usermgr.check(max_failed=200)["ok"])

    def test_a_frozen_manager_is_bounded(self):
        self.knob("hang", 5)
        t0 = time.monotonic()
        r = usermgr.check(timeout=0.5)
        self.assertLess(time.monotonic() - t0, 4)
        self.assertFalse(r["ok"])
        self.assertIn("did not answer", r["reason"])

    def test_no_systemctl(self):
        os.environ["SW_SYSTEMCTL"] = os.path.join(self.dir, "no-systemctl")
        r = usermgr.check()
        self.assertFalse(r["ok"])
        self.assertIn("could not run", r["reason"])

    def test_cached(self):
        n, t = [0], [0.0]

        def fn():
            n[0] += 1
            return {"ok": n[0] > 1, "reason": "x"}
        c = usermgr.Cached(ok_ttl=30, bad_ttl=60, clock=lambda: t[0], fn=fn)
        self.assertFalse(c()["ok"])
        t[0] = 59
        self.assertFalse(c()["ok"])                   # a bad answer is kept 60 s
        t[0] = 61
        self.assertTrue(c()["ok"])
        self.assertEqual(n[0], 2)

    def test_cli(self):
        cli = [sys.executable, "-I", os.path.join(REPO, "worker", "usermgr.py")]
        r = subprocess.run(cli, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("ok: running"))
        self.knob("failed", 500)
        r = subprocess.run(cli + ["--json"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)["failed"], 500)


class Follow(unittest.TestCase):
    def setUp(self):
        import tempfile, shutil
        self.d = tempfile.mkdtemp(prefix="sga-follow-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.stream = os.path.join(self.d, "s.jsonl")

    def test_whole_lines_then_the_tail_at_the_end(self):
        tl = tasklog.TaskLog(os.path.join(self.d, "t.log"))
        done = threading.Event()
        th = threading.Thread(target=tl.follow, args=(self.stream, done, 0, 0.05))
        th.start()
        with open(self.stream, "ab") as fh:           # the file appears after the follower starts
            fh.write(b'{"type": "assistant", "message": {"content": [{"type": "text", "text": "Hel')
            fh.flush()
            time.sleep(0.2)
            self.assertEqual(tl.offset, 0)            # half a line is never fed
            fh.write(b'lo."}]}}\nplain tail')
        time.sleep(0.3)
        done.set()
        th.join(5)
        self.assertFalse(th.is_alive())
        tl.close()
        log = rd(os.path.join(self.d, "t.log"))
        self.assertIn("assistant: Hello.", log)
        self.assertIn("output: plain tail", log)
        self.assertEqual(tl.offset, os.path.getsize(self.stream))

    def test_resume_at_an_offset(self):
        with open(self.stream, "wb") as fh:
            fh.write(b"first\nsecond\n")
        tl = tasklog.TaskLog(os.path.join(self.d, "t.log"))
        self.addCleanup(tl.close)
        done = threading.Event()
        done.set()
        tl.follow(self.stream, done, offset=len(b"first\n"))
        self.assertEqual(tl.report(), "second\n")
        self.assertEqual(tl.offset, 13)

    def test_no_file_at_all(self):
        tl = tasklog.TaskLog(os.path.join(self.d, "t.log"))
        self.addCleanup(tl.close)
        done = threading.Event()
        done.set()
        tl.follow(self.stream, done)
        self.assertEqual(tl.report(), "")


class DispatchUnits(WorkerHome):
    def setUp(self):
        super().setUp()
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="fix the docs", ts=self.ts))
        self.fake = self.systemd["SW_FAKE_SYSTEMD_DIR"]
        self.render()

    def test_a_run_goes_through_its_unit(self):
        self.queue(self.task(self.ts, tid=TID))
        self.dispatch()
        self.assertIn(TID + ".md", self.tasks("done"))
        with open(os.path.join(self.fake, "calls")) as fh:
            runs = [c for c in map(json.loads, fh) if c["tool"] == "systemd-run"]
        self.assertEqual(len(runs), 1)
        self.assertIn(f"--unit=wktask-{TID}", runs[0]["args"])
        rdir = os.path.join(self.state, "runs")
        self.assertFalse(os.path.exists(os.path.join(rdir, TID + ".stream.jsonl")))   # the raw stream is gone
        self.assertFalse(os.path.exists(os.path.join(rdir, TID + ".env.json")))
        self.assertFalse(os.path.exists(os.path.join(rdir, TID + ".prompt")))
        with open(os.path.join(rdir, TID + ".exit.json")) as fh:
            self.assertEqual(json.load(fh)["code"], 0)
        self.assertIn("Changed README.", self.outcome("done", TID))
        self.assertEqual(rd(os.path.join(self.claude_log, "prompt")).count("fix the docs"), 1)

    def test_a_sick_user_manager_leaves_the_task_queued(self):
        with open(os.path.join(self.fake, "failed"), "w") as fh:
            fh.write("500")
        self.queue(self.task(self.ts, tid=TID))
        out = self.dispatch()
        self.assertEqual(self.tasks("queue"), [TID + ".json"])
        self.assertFalse(os.path.exists(os.path.join(self.claude_log, "runs")))      # nothing ran
        self.assertIn("500 failed units", out)
        ev = [e for e in self.worker_log() if e["event"] == "waiting-for-user-manager"]
        self.assertEqual(len(ev), 1)
        os.unlink(os.path.join(self.fake, "failed"))  # healthy again: the next pass launches it
        self.dispatch()
        self.assertIn(TID + ".md", self.tasks("done"))

    def test_a_unit_that_cannot_start_is_a_failed_run(self):
        d = load_dispatch()
        d.log = lambda *a, **k: None
        open(os.path.join(self.fake, "refuse"), "w").close()
        os.makedirs(d.task_dir(TID), exist_ok=True)
        wt = os.path.join(self.dir, "wt")
        os.makedirs(wt)
        run = {}
        status, code, stdout, stderr, marked = d.run_worker(TID, wt, "prompt", 60, run=run)
        self.assertEqual((status, code, stdout, marked), ("failed", None, "", False))
        self.assertIn(f"wktask-{TID} could not be started", stderr)
        self.assertFalse(os.path.exists(os.path.join(self.claude_log, "runs")))      # no child fallback
        self.assertNotIn("unit", run)

    def test_the_run_record_names_the_unit(self):
        d = load_dispatch()
        d.log = lambda *a, **k: None
        open(os.path.join(self.claude_log, "hold"), "w").close()
        os.makedirs(d.task_dir(TID), exist_ok=True)
        wt = os.path.join(self.dir, "wt")
        os.makedirs(wt)
        seen, run = {}, {}
        rp = d.runrec.run_path(d.STATE_DIR, TID)

        def tick():
            if not seen and os.path.exists(rp):
                with open(rp) as fh:
                    seen.update(json.load(fh))
            return "cancelled" if seen else None
        d.CANCEL_GRACE = 2
        status, *_ = d.run_worker(TID, wt, "prompt", 60, wrapup_s=0, tick=tick, run=run, record={"x": 1})
        self.assertEqual(status, "cancelled")
        self.assertEqual(seen["unit"]["unit"], f"wktask-{TID}")
        self.assertIsInstance(seen["unit"]["pid"], int)
        self.assertEqual((seen["_schema"], seen["ctx"], seen["owner_epoch"]), (1, {"x": 1}, 0))
        self.assertEqual(run["unit"], f"wktask-{TID}")
        self.assertTrue(os.path.exists(rp))           # finish_run removes it once the result is recorded

if __name__ == "__main__":
    unittest.main()
