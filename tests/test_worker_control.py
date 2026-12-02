"""B9.3 (blue/green design): one leader, only from its unit; the handover with several running tasks;
nothing new starts once a handover is asked for (also mid merge step); a handover never requeues a task.

Every dispatcher here runs against the fake systemd (tests/fixtures/fake-systemd): never a real manager.
SW_ALLOW_FOREGROUND=1 is in every test's environment (tests/common.py); the tests of the unit check
drop it and point SW_CGROUP_FILE at a fake /proc/self/cgroup."""
import importlib.util, json, os, signal, subprocess, sys, threading, time, unittest

from common import OWNER, direct_msg, stop_fake_units
from worker_common import REPO, WorkerHome

sys.path.insert(0, os.path.join(REPO, "worker"))
sys.path.insert(0, os.path.join(REPO, "worker", "hooks"))
import interrupts  # noqa: E402
import runrec  # noqa: E402

DISPATCH = os.path.join(REPO, "worker", "dispatch.py")
A, B = "T20261130150000-c0c0a1", "T20261130150001-c0c0b2"
IN_UNIT = "0::/user.slice/user-1001.slice/user@1001.service/app.slice/signal-worker.service\n"
IN_PANE = "0::/user.slice/user-1001.slice/user@1001.service/app.slice/herdr.service\n"


def wait_for(pred, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
    except OSError:
        return False


def load_dispatch():
    spec = importlib.util.spec_from_file_location("dispatch_control_under_test", DISPATCH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Pure(unittest.TestCase):
    def test_a_handover_never_counts_as_an_interruption(self):
        for status in ("interrupted", "done", "failed"):
            self.assertFalse(interrupts.interrupted_by_harness(status, "handover", "Continue from here", True))
        self.assertTrue(interrupts.interrupted_by_harness("interrupted", "restart", "", True))


class Control(WorkerHome):
    def setUp(self):
        super().setUp()
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="fix the docs", ts=self.ts),
                            direct_msg(OWNER, text="fix the tests", ts=self.ts + 1))
        self.fake = self.systemd["SW_FAKE_SYSTEMD_DIR"]
        self.addCleanup(stop_fake_units, self.fake)
        self.env["SW_POLL_SECONDS"] = "0.5"
        self.env["SW_SYNC_SECONDS"] = "0.3"
        self.render()

    def cgroup(self, text):
        p = os.path.join(self.dir, "cgroup")
        with open(p, "w") as fh:
            fh.write(text)
        env = dict(self.env, SW_CGROUP_FILE=p)
        env.pop("SW_ALLOW_FOREGROUND")
        return env

    def run_once(self, env):
        return subprocess.run([sys.executable, "-B", DISPATCH, "--once"], env=env, capture_output=True, text=True,
                              timeout=120)

    def events(self, name):
        return [e for e in self.worker_log() if e["event"] == name]

    def started(self):
        p = os.path.join(self.claude_log, "runs")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [l.split()[1] for l in fh if l.startswith("start")]

    def lifecycle_events(self):
        d = os.path.join(self.data, "tasks", "events")
        out = []
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            with open(os.path.join(d, n)) as fh:
                out.append(json.load(fh)["text"])
        return out

    def leader(self, tids):
        open(os.path.join(self.claude_log, "hold"), "w").close()
        for i, t in enumerate(tids):
            self.queue(self.task(self.ts + i, tid=t))
        p = subprocess.Popen([sys.executable, "-B", DISPATCH], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        ok = wait_for(lambda: all(os.path.exists(runrec.run_path(self.state, t)) for t in tids)
                      and len(self.started()) == len(tids))
        self.assertTrue(ok, "the tasks never started")
        return p

    # -------------------------------------------------------------- one leader, from its unit
    def test_outside_the_unit_it_refuses_before_it_leads(self):
        r = self.run_once(self.cgroup(IN_PANE))
        self.assertEqual(r.returncode, 78, r.stdout + r.stderr)
        self.assertIn("not running inside signal-worker.service", r.stdout)
        self.assertIn("herdr.service", r.stdout)
        self.assertIn("SW_ALLOW_FOREGROUND=1", r.stdout)
        self.assertEqual(len(self.events("refused-outside-unit")), 1)
        self.assertIsNone(runrec.read_leader(self.state))      # never took an epoch
        self.assertFalse(self.events("dispatcher-start"))

    def test_inside_the_unit_it_starts(self):
        r = self.run_once(self.cgroup(IN_UNIT))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(runrec.read_leader(self.state)["epoch"], 1)
        with open(os.path.join(self.state, "status.json")) as fh:
            st = json.load(fh)
        self.assertTrue(st["systemd"])
        self.assertEqual(st["leader_epoch"], 1)
        self.assertIn("release", st)

    def test_a_second_dispatcher_is_refused_while_one_leads(self):
        p = self.leader([A])
        r = self.run_once(self.env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("another dispatcher is already running", r.stdout + r.stderr)
        self.assertEqual(runrec.read_leader(self.state)["epoch"], 1)   # the second never took an epoch
        open(os.path.join(self.claude_log, "release"), "w").close()
        self.assertTrue(wait_for(lambda: A + ".md" in self.tasks("done")))
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=60)

    # -------------------------------------------------------------- the handover
    def test_handover_with_two_running_tasks(self):
        p = self.leader([A, B])
        self.assertEqual(sorted(self.started()), [A, B])
        with open(os.path.join(self.state, "status.json")) as fh:
            st = json.load(fh)
        self.assertEqual(st["leader_epoch"], 1)
        p.send_signal(signal.SIGUSR1)
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("handed over 2 running task(s)", out)
        with open(runrec.handover_path(self.state)) as fh:
            self.assertEqual(sorted(json.load(fh)["tasks"]), [A, B])
        self.assertEqual(len(self.events("handed-over")), 2)

        open(os.path.join(self.claude_log, "release"), "w").close()
        r = self.run_once(dict(self.env, SW_LIFECYCLE_EVENTS="1"))     # the next leader, epoch 2
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(runrec.read_leader(self.state)["epoch"], 2)
        self.assertEqual(sorted(e["id"] for e in self.events("unit-adopted")), [A, B])
        for t in (A, B):
            md = self.outcome("done", t)
            self.assertIn("- status: done", md)
            self.assertNotIn("interrupted", md)
        self.assertEqual(len(self.events("finish")), 2)
        self.assertFalse(self.events("requeue-scheduled"))
        self.assertFalse(os.listdir(os.path.join(self.state, "retry-queue"))
                         if os.path.isdir(os.path.join(self.state, "retry-queue")) else [])
        self.assertEqual(len(self.started()), 2)                    # never relaunched
        texts = self.lifecycle_events()
        self.assertFalse([t for t in texts if "DISPATCHER STARTED" in t and "handover" in t], texts)
        self.assertFalse([t for t in texts if "DISPATCHER STOPPED" in t and "handover" in t], texts)
        self.assertEqual(len([t for t in texts if "DISPATCHER STARTED" in t]), 1, texts)   # only the first leader

    def test_nothing_starts_once_a_handover_is_asked_for(self):
        """The loop sees SIGUSR1 between passes: a task queued after it waits for the next leader."""
        p = self.leader([A])
        p.send_signal(signal.SIGUSR1)
        self.queue(self.task(self.ts + 1, tid=B))
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out)
        self.assertIn(B + ".json", self.tasks("queue"))
        self.assertFalse(os.path.exists(runrec.run_path(self.state, B)))


class InProcess(WorkerHome):
    """one_pass and handover() with the dispatcher module loaded in this process (no units started)."""

    def setUp(self):
        super().setUp()
        self.render()
        self.d = load_dispatch()
        self.d.HANDOVER.clear()
        self.d.STOP.clear()
        self.addCleanup(self.d.HANDOVER.clear)
        w = {"max_parallel": 2, "allow_push": False, "stall_minutes": 30}
        self.d.load_config = lambda: ({}, w)                  # the module's config paths are another test's
        for name in ("note_repos", "housekeeping", "supersede_requests", "backlog_requests", "backlog_cancels",
                     "claims_tick", "flush_cancels", "auto_enqueue_tick", "review_poll", "idle_check", "flow_tick",
                     "daily_digest"):
            setattr(self.d, name, lambda *a, **k: None)
        self.d.rendered_matches = lambda w: True

    def test_a_handover_during_the_merge_step_lets_it_finish_and_starts_nothing(self):
        d, calls = self.d, []

        def merge_parts(w):
            calls.append("merge")
            d.HANDOVER["at"] = time.monotonic()               # SIGUSR1 arrives mid merge step
            time.sleep(0.2)
            calls.append("merged")
        d.merge_parts = merge_parts
        d.drain_queue = lambda *a, **k: calls.append("drain") or (0, False)
        d.start_retries = lambda *a, **k: calls.append("retries") or 0
        d.backlog_start = lambda *a, **k: calls.append("backlog")
        self.assertEqual(d.one_pass({}), 0)
        self.assertEqual(calls, ["merge", "merged"])

    def test_a_pass_with_a_handover_pending_starts_no_merge_step(self):
        d, calls = self.d, []
        d.HANDOVER["at"] = time.monotonic()
        d.merge_parts = lambda w: calls.append("merge")
        d.drain_queue = lambda *a, **k: calls.append("drain") or (0, False)
        self.assertEqual(d.one_pass({}), 0)
        self.assertEqual(calls, [])

    def entry(self, phase):
        th = threading.Thread(target=lambda: None)
        th.start()
        return {"phase": phase, "thread": th, "res": None}

    def test_the_handover_defers_while_a_task_finishes_then_hands_over(self):
        d = self.d
        d.HANDOVER_DEFER = 10
        active = {A: self.entry("finishing"), B: self.entry("worker")}
        threading.Timer(0.6, lambda: active[A].update(phase="worker")).start()
        t0 = time.monotonic()
        self.assertTrue(d.handover(active))
        self.assertGreaterEqual(time.monotonic() - t0, 0.5)
        with open(runrec.handover_path(self.state)) as fh:
            self.assertEqual(sorted(json.load(fh)["tasks"]), [A, B])
        self.assertEqual(active, {})

    def test_the_handover_is_refused_when_the_wait_runs_out(self):
        d = self.d
        d.HANDOVER_DEFER = 0.4
        active = {A: self.entry("finishing")}
        self.assertFalse(d.handover(active))
        self.assertIn(A, active)                                 # still this leader's
        self.assertFalse(os.path.exists(runrec.handover_path(self.state)))
        self.assertTrue([e for e in self.worker_log() if e["event"] == "handover-refused"])


if __name__ == "__main__":
    unittest.main()
