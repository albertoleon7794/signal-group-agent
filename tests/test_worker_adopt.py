"""B9.2 (blue/green design): durable run records, the leader epoch, SIGUSR1 handover and adoption.

A running task survives its dispatcher exiting (a handover on SIGUSR1, or kill -9); the next dispatcher
(the new leader, epoch + 1) adopts its unit from runs/<id>.run.json, follows it to the end and records its
result exactly once. A unit that is gone without an exit record is recovered as interrupted; a record owned
by a newer epoch is left alone; a record whose task was already recorded is only removed.

Every dispatcher here runs against the fake systemd (tests/fixtures/fake-systemd): never a real manager."""
import json, os, signal, subprocess, sys, time, unittest

from common import OWNER, direct_msg, stop_fake_units
from worker_common import REPO, WorkerHome

sys.path.insert(0, os.path.join(REPO, "worker"))
sys.path.insert(0, os.path.join(REPO, "worker", "hooks"))
import runrec  # noqa: E402
import statefmt  # noqa: E402

DISPATCH = os.path.join(REPO, "worker", "dispatch.py")
TID = "T20261130140000-adad01"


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


class RunRec(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.d = tempfile.mkdtemp(prefix="runrec-")
        self.addCleanup(__import__("shutil").rmtree, self.d, True)

    def test_epochs_go_up_and_are_stamped(self):
        self.assertEqual(runrec.take_leadership(self.d, "abc")[0], 1)
        e, prev = runrec.take_leadership(self.d, "def")
        self.assertEqual((e, prev["epoch"], prev["release"]), (2, 1, "abc"))
        with open(runrec.leader_path(self.d)) as fh:
            raw = json.load(fh)
        self.assertEqual((raw["_schema"], raw["pid"], raw["release"]), (1, os.getpid(), "def"))

    def test_handover_is_read_once(self):
        runrec.write_handover(self.d, 3, ["T2", "T1"], "abc")
        ho = runrec.take_handover(self.d)
        self.assertEqual((ho["epoch"], ho["tasks"]), (3, ["T1", "T2"]))
        self.assertIsNone(runrec.take_handover(self.d))

    def test_a_future_run_record_is_refused_not_empty(self):
        os.makedirs(os.path.join(self.d, "runs"))
        with open(runrec.run_path(self.d, TID), "w") as fh:
            json.dump({"_schema": 9, "tid": TID}, fh)
        with self.assertRaises(statefmt.StateVersionError):
            runrec.load_run(self.d, TID)

    def test_registered(self):
        for f in ("runs/X.run.json", "runs/X.exit.json", "leader.json", "handover.json"):
            self.assertIsNotNone(statefmt.spec_for(os.path.join(self.d, f)), f)
        self.assertIsNone(statefmt.spec_for(os.path.join(self.d, "runs/X.pid.json")))   # gone with B9.2

    def test_replay_rebuilds_the_report_without_logging(self):
        import tasklog
        stream, logf = os.path.join(self.d, "s.jsonl"), os.path.join(self.d, "logs", "t.log")
        res = json.dumps({"type": "result", "result": "Changed README."}) + "\n"
        with open(stream, "w") as fh:
            fh.write("plain\n" + res + json.dumps({"type": "system"}) + "\n")
        t = tasklog.TaskLog(logf)
        t.replay(stream, len("plain\n" + res))
        t.close()
        self.assertEqual((t.report(), t.plain), ("Changed README.\n", ["plain"]))
        self.assertEqual(os.path.getsize(logf), 0)

    def test_the_unit_does_not_restart_into_an_unknown_state_version(self):
        with open(os.path.join(REPO, "service", "signal-worker.service.template")) as fh:
            self.assertIn(f"RestartPreventExitStatus={statefmt.EXIT_UNKNOWN_VERSION}\n", fh.read())


class Adoption(WorkerHome):
    def setUp(self):
        super().setUp()
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="fix the docs", ts=self.ts))
        self.fake = self.systemd["SW_FAKE_SYSTEMD_DIR"]
        self.addCleanup(stop_fake_units, self.fake)
        self.env["SW_POLL_SECONDS"] = "0.5"
        self.env["SW_SYNC_SECONDS"] = "0.3"
        self.render()
        self.runs = os.path.join(self.state, "runs")
        self.running_file = os.path.join(self.data, "tasks", "running", TID + ".json")

    def leader(self):
        """A long-running dispatcher (no --once), holding the fake claude until `release` appears."""
        open(os.path.join(self.claude_log, "hold"), "w").close()
        self.queue(self.task(self.ts, tid=TID))
        p = subprocess.Popen([sys.executable, "-B", DISPATCH], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        ok = wait_for(lambda: os.path.exists(runrec.run_path(self.state, TID))
                      and os.path.exists(os.path.join(self.claude_log, "pid")))
        self.assertTrue(ok, "the task never started")
        with open(os.path.join(self.claude_log, "pid")) as fh:
            self.claude = int(fh.read())
        return p

    def events(self, name, tid=TID):
        return [e for e in self.worker_log() if e["event"] == name and (tid is None or e.get("id") == tid)]

    def systemd_runs(self):
        with open(os.path.join(self.fake, "calls")) as fh:
            return [c for c in map(json.loads, fh) if c["tool"] == "systemd-run"]

    def assert_recorded_once(self):
        self.assertEqual(self.tasks("done").count(TID + ".md"), 1)
        self.assertFalse(os.path.exists(self.running_file))
        self.assertEqual(len(self.events("finish")), 1)
        with open(os.path.join(self.state, "ledger.jsonl")) as fh:
            launched = [e for e in map(json.loads, fh) if e.get("launched") == TID]
        self.assertEqual(len(launched), 1)                     # the approval is used once
        self.assertEqual(len(self.systemd_runs()), 1)          # one unit, never relaunched
        self.assertFalse(os.path.exists(runrec.run_path(self.state, TID)))
        self.assertFalse(os.path.exists(os.path.join(self.runs, TID + ".stream.jsonl")))
        self.assertIn("Changed README.", self.outcome("done", TID))
        self.assertIn("- status: done", self.outcome("done", TID))

    def test_handover_then_the_next_leader_adopts_and_records_once(self):
        p = self.leader()
        p.send_signal(signal.SIGUSR1)
        p.send_signal(signal.SIGUSR1)                          # a second one is ignored
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("handed over 1 running task(s)", out)
        self.assertTrue(alive(self.claude))                    # the task never noticed
        self.assertTrue(os.path.exists(self.running_file))
        self.assertNotIn(TID + ".md", self.tasks("done"))
        with open(runrec.handover_path(self.state)) as fh:
            ho = json.load(fh)
        self.assertEqual((ho["epoch"], ho["tasks"]), (1, [TID]))
        rr = runrec.load_run(self.state, TID)
        self.assertEqual(rr["owner_epoch"], 1)
        self.assertEqual(len(self.events("handed-over")), 1)
        stop = [e for e in self.worker_log() if e["event"] == "dispatcher-stop"]
        self.assertEqual(stop[-1]["reason"], "handover")
        self.assertFalse(self.events("orphan-worker-killed", None))
        self.assertFalse(any(e.get("event") == "dispatcher" and "STOPPED" in str(e) for e in self.worker_log()))

        open(os.path.join(self.claude_log, "release"), "w").close()
        self.dispatch()                                        # the next leader (epoch 2)
        self.assertEqual(runrec.read_leader(self.state)["epoch"], 2)
        self.assertFalse(os.path.exists(runrec.handover_path(self.state)))
        ad = self.events("unit-adopted")
        self.assertEqual((len(ad), ad[0]["epoch"]), (1, 2))
        self.assert_recorded_once()
        self.assertFalse(self.events("handover-not-adopted", None))
        with open(os.path.join(self.data, "tasks", "logs", TID + ".log")) as fh:
            log = fh.read()
        self.assertIn("run handed over", log)
        self.assertIn("run adopted", log)
        self.assertEqual(log.count("Changed README."), 1)      # nothing read twice across the handover

    def test_kill_9_then_the_next_leader_adopts_and_records_once(self):
        p = self.leader()
        p.kill()
        p.wait(timeout=10)
        self.assertTrue(alive(self.claude))
        open(os.path.join(self.claude_log, "release"), "w").close()
        self.dispatch()
        self.assertEqual(len(self.events("unit-adopted")), 1)
        self.assertFalse(self.events("orphan-worker-killed", None))
        self.assert_recorded_once()

    def test_a_task_that_ends_while_no_leader_runs_is_recorded_once(self):
        p = self.leader()
        p.send_signal(signal.SIGUSR1)
        p.communicate(timeout=60)
        open(os.path.join(self.claude_log, "release"), "w").close()
        self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(self.runs, TID + ".exit.json"))))
        self.dispatch()
        self.assert_recorded_once()

    def test_a_unit_gone_without_an_exit_record_is_recovered_as_interrupted(self):
        p = self.leader()
        p.send_signal(signal.SIGUSR1)
        p.communicate(timeout=60)
        stop_fake_units(self.fake)                             # SIGKILL: wkrun writes nothing
        self.assertTrue(wait_for(lambda: not alive(self.claude)))
        open(os.path.join(self.claude_log, "release"), "w").close()
        self.dispatch()
        self.assertFalse(self.events("unit-adopted"))
        md = self.outcome("done", TID)
        self.assertIn("- status: interrupted", md)
        self.assertIn("Requeued", md)                          # today's crash path: requeued once on its approval
        self.assertIn("(unit-lost", md)                        # B9.3: the cause is the lost unit, never the handover
        self.assertFalse(os.path.exists(runrec.run_path(self.state, TID)))

    def test_a_newer_leaders_run_is_left_alone(self):
        os.makedirs(self.runs, exist_ok=True)
        os.makedirs(os.path.dirname(self.running_file), exist_ok=True)
        with open(self.running_file, "w") as fh:
            json.dump(self.task(self.ts, tid=TID), fh)
        runrec.save_run(self.state, TID, {"unit": {"tid": TID, "unit": "wktask-" + TID, "pid": None},
                                          "started_wall": time.time(), "owner_epoch": 99, "ctx": {"job": {}}})
        self.dispatch()
        self.assertEqual(len(self.events("adopt-refused-newer-epoch")), 1)
        self.assertTrue(os.path.exists(self.running_file))     # not recovered, not adopted
        self.assertTrue(os.path.exists(runrec.run_path(self.state, TID)))
        self.assertNotIn(TID + ".md", self.tasks("done"))

    def test_a_record_whose_result_is_recorded_is_only_removed(self):
        runrec.save_run(self.state, TID, {"unit": {"tid": TID, "unit": "wktask-" + TID}, "owner_epoch": 1})
        self.dispatch()
        self.assertEqual(len(self.events("run-record-stale")), 1)
        self.assertFalse(os.path.exists(runrec.run_path(self.state, TID)))
        self.assertNotIn(TID + ".md", self.tasks("done"))

    def test_a_failed_handover_write_keeps_the_leader_running(self):
        os.makedirs(runrec.handover_path(self.state))          # a dir: the rename fails
        p = self.leader()
        p.send_signal(signal.SIGUSR1)
        self.assertTrue(wait_for(lambda: self.events("handover-write-failed", None)))
        self.assertIsNone(p.poll())                            # still the leader
        open(os.path.join(self.claude_log, "release"), "w").close()
        self.assertTrue(wait_for(lambda: TID + ".md" in self.tasks("done")))
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=60)
        self.assertEqual(len(self.events("finish")), 1)
        self.assertFalse(self.events("handed-over"))


if __name__ == "__main__":
    unittest.main()
