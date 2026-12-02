"""worker/heartbeat.py and worker/interrupts.py, pure parts (2026-11-29 proposal items 1.1, 1.2 and
section 2): status.json writes, the down and stall checks on a fake clock, the run record and the stop
intent, the snapshot, and the requeue's bookkeeping. Temp dirs only."""
import json, os, shutil, sys, tempfile, threading, time, unittest

from common import REPO

sys.path.insert(0, os.path.join(REPO, "worker"))
import heartbeat  # noqa: E402
import housekeep  # noqa: E402
import interrupts  # noqa: E402

T0 = 1_800_000_000.0


def iso(t):
    return heartbeat.iso(t)


class Tmp(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="hb-")
        self.addCleanup(shutil.rmtree, self.d, True)

    def p(self, *n):
        return os.path.join(self.d, *n)


class Files(Tmp):
    def test_write_json_is_atomic_and_readable(self):
        heartbeat.write_json(self.p("a", "s.json"), {"x": 1})
        self.assertEqual(heartbeat.read_json(self.p("a", "s.json")), {"x": 1})
        self.assertEqual([n for n in os.listdir(self.p("a")) if n.endswith(".tmp")], [])
        self.assertIsNone(heartbeat.read_json(self.p("missing.json")))
        with open(self.p("bad.json"), "w") as fh:
            fh.write("[1]")
        self.assertIsNone(heartbeat.read_json(self.p("bad.json")))

    def test_parse_applied(self):
        with open(self.p("config.applied"), "w") as fh:
            fh.write("commit " + "a" * 40 + "\nsource /x\napplied 2026-11-29T10:00:00Z by dev\nsha256 " + "b" * 64 + "\n")
        o = heartbeat.parse_applied(self.p("config.applied"))
        self.assertEqual(o["commit"], "a" * 40)
        self.assertEqual(o["sha256"], "b" * 64)
        self.assertEqual(heartbeat.parse_applied(self.p("none")), {})

    def test_newest_mtime_sees_the_worktree_but_skips_build_output(self):
        wt = self.p("wt")
        os.makedirs(os.path.join(wt, "src"))
        os.makedirs(os.path.join(wt, "node_modules"))
        f, nm = os.path.join(wt, "src", "a.txt"), os.path.join(wt, "node_modules", "x.js")
        for x in (f, nm):
            with open(x, "w") as fh:
                fh.write("x")
        os.utime(wt, (T0, T0))
        os.utime(os.path.join(wt, "src"), (T0, T0))
        os.utime(os.path.join(wt, "node_modules"), (T0, T0))
        os.utime(f, (T0 + 50, T0 + 50))
        os.utime(nm, (T0 + 500, T0 + 500))            # inside node_modules: not looked at
        self.assertEqual(heartbeat.newest_mtime([self.p("missing")], wt), T0 + 50)
        out = self.p("run.out")
        with open(out, "w"):
            pass
        os.utime(out, (T0 + 90, T0 + 90))
        self.assertEqual(heartbeat.newest_mtime([out], wt), T0 + 90)
        self.assertIsNone(heartbeat.newest_mtime([self.p("nope")]))


class Unit(Tmp):
    def test_in_unit_reads_the_cgroup(self):
        with open(self.p("cg"), "w") as fh:
            fh.write("0::/user.slice/user-1001.slice/user@1001.service/app.slice/signal-worker.service\n")
        self.assertTrue(heartbeat.in_unit("signal-worker", self.p("cg")))
        self.assertFalse(heartbeat.in_unit("signal-agent", self.p("cg")))
        self.assertFalse(heartbeat.in_unit("signal-worker", self.p("missing")))


class Checks(unittest.TestCase):
    def st(self, age, **kw):
        return dict({"updated_at": iso(T0 - age), "state": "running", "running": []}, **kw)

    def test_down_after_two_minutes(self):
        self.assertFalse(heartbeat.down(self.st(30), T0)[0])
        self.assertFalse(heartbeat.down(self.st(120), T0)[0])
        down, why = heartbeat.down(self.st(121), T0)
        self.assertTrue(down)
        self.assertIn("121 s old", why)
        self.assertTrue(heartbeat.down(None, T0)[0])
        self.assertTrue(heartbeat.down(self.st(1, state="stopped", stopped_at=iso(T0)), T0)[0])

    def test_stalled_only_quiet_worker_phases(self):
        st = self.st(5, running=[
            {"id": "A", "phase": "worker", "last_output": iso(T0 - 21 * 60)},
            {"id": "B", "phase": "worker", "last_output": iso(T0 - 19 * 60)},
            {"id": "C", "phase": "ci", "last_output": iso(T0 - 60 * 60)},
            {"id": "D", "phase": "worker", "last_output": iso(T0 - 60 * 60), "stopping": True},
            {"id": "E", "phase": "worker", "last_output": None}])
        self.assertEqual(heartbeat.stalled(st, T0), [("A", 21)])
        self.assertEqual([t for t, _ in heartbeat.stalled(st, T0, minutes=10)], ["A", "B"])

    def test_snapshot(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        for n in ("T1.json", ".T2.tmp"):
            open(os.path.join(d, n), "w").close()
        active = {"T9": {"repo": "wallet", "phase": "worker", "branch": "worker/x", "pr": None, "worktree": "/w",
                         "stop_deadline": None}}
        backlogs = {"B1": {"state": "active", "parts": [{"state": "merging", "repo": "wallet", "pr": 7,
                                                         "phase": "queued", "phase_since": "s"},
                                                        {"state": "pending"}]},
                    "B2": {"state": "finished", "parts": [{"state": "merging"}]}}
        o = heartbeat.snapshot(active, {"T3"}, backlogs, d, [("p", {"tid": "T4", "of": "T0", "kind": "interrupted",
                                                                    "due": T0})],
                               lambda tid, a: T0 - 60, T0)
        self.assertEqual(o["queue"], ["T1"])
        self.assertEqual(o["held"], ["T3"])
        self.assertEqual(o["running"][0]["last_output_age_s"], 60)
        self.assertEqual(o["running"][0]["id"], "T9")
        self.assertEqual(o["retry_queue"][0]["kind"], "interrupted")
        self.assertEqual(o["merge_trains"], [{"backlog": "B1", "part": 1, "repo": "wallet", "pr": 7, "phase": "queued",
                                              "since": "s"}])
        self.assertEqual([b["id"] for b in o["backlogs"]], ["B1"])


class RunRecord(Tmp):
    def test_a_run_never_marked_stopped_was_a_crash(self):
        path = self.p("run.json")
        self.assertIsNone(heartbeat.begin_run(path, 111, T0))
        prev = heartbeat.begin_run(path, 222, T0 + 5)            # 111 never recorded a stop
        self.assertEqual(heartbeat.previous_cause(prev)[0], "crash")
        heartbeat.end_run(path, 222, "config_stale", "the rendered worker settings ...", T0 + 9)
        prev = heartbeat.begin_run(path, 333, T0 + 10)
        self.assertEqual(heartbeat.previous_cause(prev), ("config_stale", "the rendered worker settings ..."))
        heartbeat.end_run(path, 999, "signal", "x")               # another pid's stop never overwrites
        self.assertEqual(heartbeat.read_json(path)["state"], "running")
        self.assertEqual(heartbeat.previous_cause(None), (None, None))

    def test_the_intent_counts_only_for_its_pid_and_while_fresh(self):
        path = self.p("intent.json")
        heartbeat.write_intent(path, "restart", 42, "stalled", "D1", T0)
        self.assertIsNone(heartbeat.take_intent(path, 43, T0))     # another pid: dropped
        self.assertFalse(os.path.exists(path))
        heartbeat.write_intent(path, "restart", 42, "stalled", "D1", T0)
        self.assertIsNone(heartbeat.take_intent(path, 42, T0 + heartbeat.INTENT_MAX_AGE + 1))
        heartbeat.write_intent(path, "owner_stop", 42, "done for today", None, T0)
        got = heartbeat.take_intent(path, 42, T0 + 5)
        self.assertEqual(got["reason"], "owner_stop")
        self.assertFalse(os.path.exists(path))
        self.assertEqual(heartbeat.signal_cause(got, "SIGTERM")[0], "owner_stop")
        self.assertEqual(heartbeat.signal_cause(None, "SIGTERM")[0], "signal")
        r, d = heartbeat.signal_cause({"reason": "restart", "why": "stalled", "request": "D1"}, "SIGTERM")
        self.assertEqual(r, "restart")
        self.assertIn("D1", d)

    def test_crash_summary_names_the_exception_and_frames(self):
        try:
            {}["missing"]
        except KeyError as e:
            s = heartbeat.crash_summary(e)
        self.assertTrue(s.startswith("KeyError: 'missing'"))
        self.assertIn("test_worker_heartbeat.py", s)


class Beat(Tmp):
    def test_writes_both_copies_on_start_flag_and_stop(self):
        now = [T0]
        snap = []
        hb = heartbeat.Heartbeat([self.p("data", "status.json"), self.p("state", "status.json")], {"pid": 7},
                                 lambda t: snap.append(t) or {"running": []}, interval=3600, clock=lambda: now[0])
        hb.start()
        self.addCleanup(hb._ev.set)
        a = heartbeat.read_json(self.p("data", "status.json"))
        self.assertEqual(a, heartbeat.read_json(self.p("state", "status.json")))
        self.assertEqual((a["pid"], a["state"], a["updated_at"]), (7, "running", iso(T0)))
        now[0] = T0 + 10
        with heartbeat.flag("merge_step"):                       # no CURRENT: a no-op
            pass
        heartbeat.CURRENT = hb
        self.addCleanup(setattr, heartbeat, "CURRENT", None)
        with heartbeat.flag("merge_step"):
            self.assertTrue(heartbeat.read_json(self.p("state", "status.json"))["flags"]["merge_step"])
        self.assertFalse(heartbeat.read_json(self.p("state", "status.json"))["flags"]["merge_step"])
        hb.tick()
        o = hb.stop("config_stale", "stale settings")
        self.assertEqual((o["state"], o["stop_reason"], o["loop_at"]), ("stopped", "config_stale", iso(T0 + 10)))

    def test_the_thread_beats_on_its_interval(self):
        hb = heartbeat.Heartbeat([self.p("s.json")], {}, lambda t: {}, interval=0.05)
        hb.start()
        self.addCleanup(hb._ev.set)
        first = os.stat(self.p("s.json")).st_mtime_ns
        end = time.monotonic() + 5
        while os.stat(self.p("s.json")).st_mtime_ns == first and time.monotonic() < end:
            time.sleep(0.02)
        self.assertNotEqual(os.stat(self.p("s.json")).st_mtime_ns, first)
        self.assertTrue(any(t.name == "heartbeat" for t in threading.enumerate()))

    def test_a_snapshot_error_still_beats(self):
        def bad(t):
            raise RuntimeError("boom")
        o = heartbeat.Heartbeat([self.p("s.json")], {}, bad).write()
        self.assertIn("boom", o["snapshot_error"])


class Requeue(Tmp):
    JOB = {"tid": "T20261129120000-aaaaaa", "task": {"id": "T20261129120000-aaaaaa", "repo": "wallet", "owner_ts": 5},
           "text": "fix the docs", "approval": None, "auth_ts": 5, "msg_ts": 5}

    def test_only_standalone_orders_are_recorded(self):
        self.assertTrue(interrupts.save_job(self.d, dict(self.JOB)))
        self.assertEqual(interrupts.load_job(self.d, self.JOB["tid"])["order"], self.JOB["tid"])
        for extra in ({"review": {"x": 1}}, {"backlog": ("B", 0)}, {"sequence_ctx": {"k": 1}}):
            self.assertIsNone(interrupts.save_job(self.d, dict(self.JOB, tid="T20261129120000-fedcba", **extra)))
        self.assertIsNone(interrupts.save_job(self.d, dict(self.JOB, task={"review_pass": True, "pr": 1})))
        interrupts.drop_job(self.d, self.JOB["tid"])
        self.assertIsNone(interrupts.load_job(self.d, self.JOB["tid"]))

    def test_which_endings_count_as_a_harness_interruption(self):
        f = interrupts.interrupted_by_harness
        self.assertTrue(f("interrupted", "signal", "", True))
        self.assertTrue(f("interrupted", "config_stale", "", True))
        self.assertFalse(f("interrupted", "owner_stop", "", True))
        self.assertFalse(f("interrupted", None, "", False))       # not stopping: a run error, not a stop
        self.assertTrue(f("done", "restart", "...\nContinue from here: step 3", True))
        self.assertFalse(f("done", "restart", "all done", True))  # it finished
        self.assertFalse(f("cancelled", "signal", "", True))
        self.assertFalse(f("timeout", "signal", "", True))

    def test_schedule_once_per_order_continuing_the_kept_worktree(self):
        rec = dict(self.JOB, order=self.JOB["tid"])
        rq, book = self.p("retry-queue"), self.p("retries.json")
        resume = {"worktree": "/w/T1", "branch": "worker/T1-x", "base": "main", "base_sha": "a" * 40}
        ok, text = interrupts.schedule(rec, self.JOB["tid"], "T20261129120001-cccccc", "signal", "SIGTERM", resume,
                                       False, book, rq, now=T0)
        self.assertTrue(ok, text)
        self.assertIn("continuing in its kept worktree /w/T1", text)
        (p, e), = housekeep.queue_due(rq, T0)
        self.assertEqual((e["kind"], e["of"], e["resume"]["worktree"]), ("interrupted", self.JOB["tid"], "/w/T1"))
        self.assertIn("[dispatcher] This run resumes task", e["job"]["task"]["note"])
        self.assertEqual(e["job"]["auth_ts"], 5)
        ok, text = interrupts.schedule(rec, self.JOB["tid"], "T20261129120002-dddddd", "signal", "", resume, False,
                                       book, rq, now=T0)
        self.assertFalse(ok)
        self.assertIn("already had its one automatic requeue", text)
        self.assertEqual(len(housekeep.queue_due(rq, T0)), 1)

    def test_without_a_worktree_a_pushed_branch_is_continued(self):
        rec = dict(self.JOB, order="O1")
        ok, text = interrupts.schedule(rec, self.JOB["tid"], "T20261129120001-cccccc", "crash", "", None, True,
                                       self.p("b.json"), self.p("q"), now=T0)
        self.assertTrue(ok)
        (p, e), = housekeep.queue_due(self.p("q"), T0)
        self.assertIsNone(e["resume"])
        self.assertIsNone(e["job"]["task"].get("branch"))       # no branch known without a resume record
        ok, _ = interrupts.schedule(dict(rec, order="O2"), "T2", "T3", "crash", "",
                                    {"worktree": None, "branch": "worker/x"}, True, self.p("b.json"), self.p("q"), now=T0)
        e = [e for _p, e in housekeep.queue_due(self.p("q"), T0) if e["tid"] == "T3"][0]
        self.assertEqual(e["job"]["task"]["branch"], "worker/x")

    def test_check_resume(self):
        root = self.p("wts")
        wt = os.path.join(root, "wallet", "T1")
        os.makedirs(wt)
        head = {wt: "worker/T1-x"}
        r = {"worktree": wt, "branch": "worker/T1-x"}
        self.assertEqual(interrupts.check_resume(r, root, [], head.get), (True, ""))
        self.assertFalse(interrupts.check_resume(r, root, [wt], head.get)[0])
        self.assertFalse(interrupts.check_resume(dict(r, branch="worker/other"), root, [], head.get)[0])
        self.assertFalse(interrupts.check_resume(dict(r, worktree="/etc"), root, [], head.get)[0])
        self.assertFalse(interrupts.check_resume(dict(r, branch="main"), root, [], head.get)[0])
        self.assertFalse(interrupts.check_resume(None, root, [], head.get)[0])
        shutil.rmtree(wt)
        self.assertIn("gone", interrupts.check_resume(r, root, [], head.get)[1])


if __name__ == "__main__":
    unittest.main()
