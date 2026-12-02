"""A graceful stop. The dispatcher's first Ctrl-C/SIGTERM starts nothing new, writes TIME-UP ("the
dispatcher is stopping") for every running task and gives it a wrap-up window
(worker.stop_wrapup_minutes; SW_STOP_WRAPUP_SECONDS here): a worker that ends inside it keeps its
status and its report says the dispatcher was stopping; one still running at the end is stopped
("interrupted"). A wk-build running at the end extends the window (and a plain timeout) once, by at
most 10 minutes. A second Ctrl-C/SIGTERM stops everything at once. The wait is bounded: drain()
gives up on a stuck thread and the dispatcher exits anyway. A cancel or a revoke also ends a CI
wait after the run."""
import importlib.util, os, signal, threading, time

from common import OWNER, direct_msg
from test_worker_cancel import Harness
from test_worker_review_pass import PRWork
from test_worker_stage_a import TID
from worker_common import DISPATCH, WorkerHome

A, B = "T20261127010101-aaaaaa", "T20261127010102-fedcba"


def load_dispatch():
    spec = importlib.util.spec_from_file_location("dispatch_stop_under_test", DISPATCH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Signals(Harness):
    def signal_and_wait(self, p, sig=signal.SIGINT, twice=False, timeout=120):
        """Send `sig` (twice: again once the stop has begun); return (stdout, seconds to exit)."""
        t0 = time.monotonic()
        p.send_signal(sig)
        if twice:
            self.assertTrue(self.wait_for(lambda: self.events("stop-requested"), timeout=30))
            p.send_signal(sig)
        out, err = p.communicate(timeout=timeout)
        self.assertEqual(p.returncode, 0, out + err)
        return out, time.monotonic() - t0

    def events(self, name):
        try:
            return [e for e in self.worker_log() if e.get("event") == name]
        except OSError:
            return []


class GracefulStop(Signals, WorkerHome):
    def setUp(self):
        super().setUp()
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="fix the docs", ts=self.ts),
                            direct_msg(OWNER, text="fix the tests", ts=self.ts + 1))
        self.env.update(SW_STOP_WRAPUP_SECONDS="30", SW_STOP_REPORT_SECONDS="0.5")
        self.render()

    def test_a_worker_that_wraps_up_in_time_keeps_its_status(self):
        self.flag("waittimeup")                               # it ends as soon as TIME-UP appears
        self.queue(self.task(self.ts, tid=A))
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: self.started() == [A]), self.runs())
        out, took = self.signal_and_wait(p)
        self.assertLess(took, 25)                             # not the 30 s window: it ended by itself
        with open(os.path.join(self.claude_log, "timeup")) as fh:
            marker = fh.read()
        self.assertIn("The dispatcher is stopping: commit and push your work in progress now", marker)
        self.assertIn("if a wk-build is running, wait for its result first", marker)
        self.assertIn('"Continue from here"', marker)
        md = self.outcome("done", A)
        self.assertIn("- status: done", md)
        self.assertIn("## Dispatcher stopping", md)
        self.assertIn("finished by itself within its wrap-up window", md)
        self.assertIn(f"`task.py submit --owner-ts <ts> --repo wallet --branch worker/{A}", md)
        self.assertNotIn("## Interrupted", md)
        self.assertIn("stopping: nothing new starts", out)
        self.assertIn("Ctrl-C again to stop now", out)
        self.assertTrue(self.events("stop-time-up"))

    def test_the_window_ends_with_interrupted(self):
        self.env["SW_STOP_WRAPUP_SECONDS"] = "2"
        self.flag("hold")                                     # ignores TIME-UP
        self.queue(self.task(self.ts, tid=A))
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: self.started() == [A]), self.runs())
        pid = self.worker_pid()
        out, took = self.signal_and_wait(p, signal.SIGTERM)
        self.assertGreaterEqual(took, 1.5)
        self.assertLess(took, 25)
        self.assertFalse(self.alive(pid))
        md = self.outcome("done", A)
        self.assertIn("- status: interrupted", md)
        self.assertIn("## Interrupted", md)
        self.assertIn("wrap-up window (worker.stop_wrapup_minutes) ran out", md)
        self.assertIn("The approval is used up", md)
        self.assertIn("is requeued once (see Requeued)", md)   # a harness stop keeps the approval (section 2)
        self.assertIn("## Requeued", md)
        self.assertRegex(out, rf"stopping: {A}: wrapping up, \d+ s left")
        self.assertIn("Ctrl-C again to stop now", out)
        self.assertTrue(self.events("stop-window-ended"))
        self.assertEqual(self.tasks("running"), [])

    def test_a_second_signal_stops_at_once(self):
        self.env["SW_STOP_WRAPUP_SECONDS"] = "120"
        self.flag("hold")
        self.queue(self.task(self.ts, tid=A))
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: self.started() == [A]), self.runs())
        out, took = self.signal_and_wait(p, twice=True)
        self.assertLess(took, 40)                             # not the 120 s window
        self.assertIn("stopping now", out)
        md = self.outcome("done", A)
        self.assertIn("- status: interrupted", md)
        self.assertIn("so the worker was stopped too", md)
        self.assertTrue(self.events("stop-now"))

    def test_nothing_new_starts_while_stopping(self):
        self.set_worker(max_parallel=1)
        self.render()
        self.env["SW_STOP_WRAPUP_SECONDS"] = "2"
        self.flag("hold")
        self.queue(self.task(self.ts, tid=A))
        self.queue(self.task(self.ts + 1, tid=B))
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: self.started() == [A]), self.runs())
        self.signal_and_wait(p)
        self.assertEqual(self.started(), [A])                 # B never started
        self.assertEqual(self.tasks("queue"), [B + ".json"])
        self.assertIn("- status: interrupted", self.outcome("done", A))


class StopUnits(WorkerHome):
    """In-process: drain() gives up on a stuck thread; the build extension; the progress lines."""

    def setUp(self):
        super().setUp()
        self.render()
        self.d = load_dispatch()
        self.logged = []
        self.d.log = lambda ev, **kw: self.logged.append(dict(kw, event=ev))
        self.d.say = lambda msg: self.logged.append({"event": "say", "msg": msg})

    def test_drain_gives_up_on_a_stuck_thread(self):
        d = self.d
        d.KILL_GRACE, d.STOP_EXIT_GRACE, d.STOP_REPORT = 0, 0.5, 0.1
        halt = threading.Event()
        self.addCleanup(halt.set)
        th = threading.Thread(target=halt.wait, daemon=True)
        th.start()
        now = time.monotonic()
        d.STOP.update(at=now, until=now + 0.3, wrap=0.3)
        active = {A: {"thread": th, "stop_deadline": now + 0.3, "phase": "finishing"}}
        t0 = time.monotonic()
        stuck = d.drain(active, reap=lambda: None)
        took = time.monotonic() - t0
        self.assertEqual(stuck, [A])
        self.assertLess(took, 10)                             # 0.3 + 5 + 0.5, bounded
        self.assertTrue(any(e["event"] == "stop-gave-up" and e["ids"] == [A] for e in self.logged))
        self.assertTrue(any(e["event"] == "say" and "Ctrl-C again to stop now" in e["msg"] for e in self.logged))

    def test_drain_returns_once_the_threads_end(self):
        d = self.d
        th = threading.Thread(target=time.sleep, args=(0.3,), daemon=True)
        th.start()
        now = time.monotonic()
        d.STOP.update(at=now, until=now + 60, wrap=60)
        active = {A: {"thread": th, "stop_deadline": now + 60, "phase": "worker"}}

        def reap():
            for t in [t for t, a in active.items() if not a["thread"].is_alive()]:
                active.pop(t)
        self.assertEqual(d.drain(active, reap=reap), [])

    def test_progress_lines(self):
        class Busy:
            def __init__(self, left):
                self.left = left

            def busy_left(self):
                return self.left
        now = time.monotonic()
        lines = self.d.stop_progress({
            A: {"phase": "worker", "broker": Busy(None), "stop_deadline": now + 42},
            B: {"phase": "worker", "broker": Busy(100.0), "stop_deadline": now + 42},
            TID: {"phase": "ci", "ci_pr": 7}})
        by = {line.split(":")[0]: line for line in lines}
        self.assertRegex(by[A], rf"^{A}: wrapping up, 4[12] s left$")
        self.assertRegex(by[B], rf"^{B}: waiting for wk-build")
        self.assertEqual(by[TID], f"{TID}: waiting for CI on #7")

    def test_build_extension_is_capped(self):
        self.assertEqual(self.d.build_extension(None), 0)
        self.assertEqual(self.d.build_extension(lambda: None), 0)
        self.assertEqual(self.d.build_extension(lambda: 30.0), 90.0)     # its time left plus a minute
        self.assertEqual(self.d.build_extension(lambda: 3600.0), 600)    # at most 10 minutes

    def run_held(self, **kw):
        """run_worker on the fake claude, held (it ignores TIME-UP)."""
        with open(os.path.join(self.claude_log, "hold"), "w"):
            pass
        os.makedirs(self.d.task_dir(A), exist_ok=True)
        wt = os.path.join(self.dir, "wt")
        os.makedirs(wt, exist_ok=True)
        t0 = time.monotonic()
        r = self.d.run_worker(A, wt, "prompt", kw.pop("timeout_s", 60), wrapup_s=0, **kw)
        return r, time.monotonic() - t0

    def test_a_timeout_during_a_build_is_extended_once(self):
        self.d.BUILD_EXTEND, self.d.KILL_GRACE = 1.5, 2
        (status, *_), took = self.run_held(timeout_s=1, busy=lambda: 100.0)
        self.assertEqual(status, "timeout")
        self.assertGreaterEqual(took, 2.4)                    # 1 s + the 1.5 s extension
        self.assertLess(took, 15)
        ext = [e for e in self.logged if e["event"] == "time-up-extended"]
        self.assertEqual(len(ext), 1)                         # once, never again

    def test_the_stop_window_is_extended_for_a_build(self):
        self.d.BUILD_EXTEND, self.d.KILL_GRACE = 1.5, 2
        run = {"stop_deadline": time.monotonic() + 0.5}
        (status, *_), took = self.run_held(run=run, busy=lambda: 100.0)
        self.assertEqual(status, "interrupted")
        self.assertGreaterEqual(took, 1.9)                    # 0.5 s + the 1.5 s extension
        self.assertLess(took, 15)
        self.assertTrue(run.get("stop_extended"))
        self.assertEqual([e["event"] for e in self.logged if e["event"].startswith("stop-")],
                         ["stop-time-up", "stop-window-extended", "stop-window-ended"])
        rr = self.d.runrec.load_run(self.d.STATE_DIR, A)    # B9.2: kept until finish_run records the result
        self.assertEqual(rr["unit"]["unit"], f"wktask-{A}")

    def test_no_build_no_extension(self):
        self.d.KILL_GRACE = 2
        run = {"stop_deadline": time.monotonic() + 0.5}
        (status, *_), took = self.run_held(run=run, busy=lambda: None)
        self.assertEqual(status, "interrupted")
        self.assertLess(took, 1.9)


class CiWaitStops(Signals, PRWork):
    """F: the CI wait after a run ends for a cancel too, not only for the dispatcher stopping."""

    def test_a_cancel_during_the_ci_wait_ends_it(self):
        pending = [{"name": "unit", "state": "PENDING", "bucket": "pending", "link": "l"}]
        self.github_full(extra=[("pr checks 7 --repo acme/wallet", pending, 8)])
        self.env.update(SW_CI_WAIT_SECONDS="600", SW_CI_POLL_SECONDS="5")
        self.mode("commit", "push")
        self.queue({"id": TID, "approved_msg": self.approve(), "repo": "wallet", "pr": 7})
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: any(c["args"][:2] == ["pr", "checks"] for c in self.gh_calls()),
                                      timeout=90), self.gh_calls())
        t0 = time.monotonic()
        r = self.task_py("cancel", TID, "--reason", "enough", "--wait", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        out, err = p.communicate(timeout=120)
        self.assertEqual(p.returncode, 0, out + err)
        self.assertLess(time.monotonic() - t0, 40)            # not the 600 s CI wait
        md = self.outcome("done", TID)
        self.assertIn("- status: done", md)                   # the run itself had finished
        self.assertIn("cut short because the job was cancelled", md)

    def test_a_stop_lets_the_ci_wait_run_until_the_window_ends(self):
        pending = [{"name": "unit", "state": "PENDING", "bucket": "pending", "link": "l"}]
        self.github_full(extra=[("pr checks 7 --repo acme/wallet", pending, 8)])
        self.env.update(SW_CI_WAIT_SECONDS="600", SW_CI_POLL_SECONDS="0.5", SW_STOP_WRAPUP_SECONDS="3",
                        SW_STOP_REPORT_SECONDS="0.5")
        self.mode("commit", "push")
        self.queue({"id": TID, "approved_msg": self.approve(), "repo": "wallet", "pr": 7})
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: any(c["args"][:2] == ["pr", "checks"] for c in self.gh_calls()),
                                      timeout=90), self.gh_calls())
        out, took = self.signal_and_wait(p)
        self.assertGreaterEqual(took, 2)                      # it kept polling inside the window
        self.assertLess(took, 30)
        self.assertIn(f"stopping: {TID}: waiting for CI on #7", out)
        md = self.outcome("done", TID)
        self.assertIn("cut short because the dispatcher was stopping", md)
        self.assertIn("## Dispatcher stopping", md)


if __name__ == "__main__":
    import unittest
    unittest.main()
