"""B9.4 (blue/green design): wk-builds run as their own units (wkbuild-<task>-<n>) and survive a handover.

The broker (worker/broker.py) starts remote-check under wkrun in a transient unit, records it in the host-only
<state dir>/builds/<task>/<n>.build.json, and on a handover (detach) lets go of it; the next leader's broker for
the task adopts it and publishes the result once. Every unit here is started by the fake systemd
(tests/fixtures/fake-systemd); the builder is never contacted (fake ssh and bun)."""
import json, os, signal, subprocess, sys, time, unittest

from common import OWNER, REPO, direct_msg, stop_fake_units
from test_worker_broker import BRANCH, TID as BTID, Base
from test_worker_stage_b import BIN, FAKE_CLAUDE_BUILD, FAKE_SSH
from worker_common import WorkerHome

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(REPO, "worker"))
import broker  # noqa: E402
import runrec  # noqa: E402

DISPATCH = os.path.join(REPO, "worker", "dispatch.py")
TID = "T20261125120000-abc123"                     # test_worker_stage_b's task id (its fake claude's branch)

# remote-check that holds until `release` appears in its dir (bounded), then passes.
HELD_BUN = ("#!/bin/sh\necho \"$@\" >> @DIR@/bun-calls\necho $$ > @DIR@/bun-pid\n"
            "echo 'remote-check: started RUN-7 on h (log ~/runs/RUN-7.log)' >&2\n"
            "i=0; while [ ! -e @DIR@/release ] && [ $i -lt 600 ]; do sleep 0.1; i=$((i+1)); done\n"
            "echo 'all 12 tests passed'\necho '[RUN-7] exit=0'\nexit 0\n")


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


class BrokerUnits(Base):
    """The Broker class with a held remote-check (test_worker_broker's fixture)."""

    def setUp(self):
        super().setUp()
        self.bun = self.fake("bun", HELD_BUN.replace("@DIR@", self.fakes))

    def release(self):
        self.flag("release")

    def bun_calls(self):
        p = os.path.join(self.fakes, "bun-calls")
        if not os.path.exists(p):
            return 0
        with open(p) as fh:
            return len(fh.read().splitlines())

    def bun_pid(self):
        assert wait_for(lambda: os.path.exists(os.path.join(self.fakes, "bun-pid")))
        with open(os.path.join(self.fakes, "bun-pid")) as fh:
            return int(fh.read())

    def units(self):
        with open(os.path.join(self.systemd["SW_FAKE_SYSTEMD_DIR"], "calls")) as fh:
            return [c for c in map(json.loads, fh) if c["tool"] == "systemd-run"]

    def started(self):
        b = self.make()
        b.start()
        self.addCleanup(lambda: b.is_alive() and b.stop())
        self.request()
        pid = self.bun_pid()
        self.assertTrue(wait_for(lambda: os.path.exists(broker.build_record_path(self.unit_dir, 1))))
        return b, pid

    def test_the_build_runs_in_its_own_unit(self):
        b, _pid = self.started()
        [call] = self.units()
        args = call["args"]
        self.assertIn(f"--unit=wkbuild-{BTID}-1", args)
        self.assertIn("--property=CollectMode=inactive-or-failed", args)
        self.assertTrue(any(a.startswith("--property=RuntimeMaxSec=") for a in args))
        self.assertNotIn("--prompt", args)                       # stdin is /dev/null
        self.assertIsNotNone(b.busy_left())
        rec = runrec._read(broker.build_record_path(self.unit_dir, 1))
        self.assertEqual((rec["n"], rec["task"], rec["unit"]["unit"]), (1, BTID, f"wkbuild-{BTID}-1"))
        self.assertEqual(rec["res"]["sha"], self.head())
        self.release()
        self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(self.resdir, "1.json"))))
        b.stop()
        r = self.result()
        self.assertEqual((r["status"], r["exit"], r["run_id"]), ("passed", 0, "RUN-7"))
        self.assertIn("all 12 tests passed", r["tail"])
        self.assertEqual(os.listdir(self.unit_dir), [])            # record and output gone once published

    def test_detach_leaves_the_build_running_and_the_next_broker_adopts_it(self):
        b, pid = self.started()
        self.assertFalse(b.detach())
        self.assertFalse(b.is_alive())
        self.assertTrue(alive(pid))                              # the build never noticed
        self.assertFalse(os.path.exists(os.path.join(self.resdir, "1.json")))
        self.assertTrue(os.path.exists(broker.build_record_path(self.unit_dir, 1)))
        self.assertEqual([e["event"] for e in self.events], ["build-unit-started", "build-handed-over"])

        b2 = self.make()                                         # the next leader's broker for the task
        b2.start()
        self.addCleanup(lambda: b2.is_alive() and b2.stop())
        self.assertTrue(wait_for(lambda: any(e["event"] == "build-adopted" for e in self.events)))
        self.assertTrue(wait_for(lambda: b2.busy_left() is not None))   # counts for the task's build extension
        self.release()
        self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(self.resdir, "1.json"))))
        b2.stop()
        r = self.result()
        self.assertEqual((r["status"], r["exit"], r["run_id"]), ("passed", 0, "RUN-7"))
        self.assertNotIn("_adopted", r)
        self.assertEqual(self.bun_calls(), 1)       # never run twice
        self.assertEqual(len(self.units()), 1)
        builds = [e for e in self.events if e["event"] == "build"]
        self.assertEqual(len(builds), 1)
        self.assertTrue(builds[0]["adopted"])
        self.assertEqual([x["n"] for x in b2.results], [1])
        self.assertFalse(os.path.exists(broker.build_record_path(self.unit_dir, 1)))

    def test_a_result_from_before_the_handover_is_never_run_again(self):
        b, _pid = self.started()
        self.release()
        self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(self.resdir, "1.json"))))
        b.detach()
        b2 = self.make()
        b2.scan()
        self.assertEqual(self.bun_calls(), 1)
        self.assertEqual([x["status"] for x in b2.results], ["passed"])   # still in the task's report

    def test_stop_ends_the_build_unit(self):
        b, pid = self.started()
        t0 = time.monotonic()
        b.stop()
        self.assertLess(time.monotonic() - t0, 15)
        self.assertTrue(wait_for(lambda: not alive(pid)))
        r = self.result()
        self.assertEqual((r["status"], r["exit"]), ("interrupted", 124))
        self.assertFalse(os.path.exists(broker.build_record_path(self.unit_dir, 1)))

    def test_an_adopted_unit_gone_without_an_exit_record_is_an_error(self):
        b, pid = self.started()
        b.detach()
        stop_fake_units(self.systemd["SW_FAKE_SYSTEMD_DIR"])     # SIGKILL: wkrun writes nothing
        self.assertTrue(wait_for(lambda: not alive(pid)))
        b2 = self.make()
        b2.scan()
        r = self.result()
        self.assertEqual((r["status"], r["exit"]), ("error", 1))
        self.assertIn("ended without a result", r["message"])

    def test_stop_units_stops_a_recovered_tasks_builds(self):
        b, pid = self.started()
        b.detach()
        stopped = broker.stop_units(self.unit_dir)
        self.assertEqual(stopped, [f"wkbuild-{BTID}-1"])
        self.assertTrue(wait_for(lambda: not alive(pid)))
        self.assertFalse(os.path.exists(self.unit_dir))

    def test_a_sick_user_manager_means_wk_heavy(self):
        b = self.make()
        b.health = lambda: {"ok": False, "reason": "is-system-running did not answer within 10 s"}
        self.request()
        b.scan()
        r = self.result()
        self.assertEqual((r["status"], r["exit"]), ("unreachable", 69))
        self.assertIn("wk-heavy", r["message"])
        self.assertEqual(self.bun_calls(), 0)

    def test_a_forged_record_for_another_unit_is_ignored(self):
        os.makedirs(self.unit_dir, exist_ok=True)
        runrec._write(broker.build_record_path(self.unit_dir, 1),
                      {"n": 1, "task": BTID, "unit": {"tid": "1", "unit": "wktask-x"}, "res": {}})
        self.release()
        self.request()
        r = self.handle()
        self.assertEqual(r["status"], "passed")                  # handled as a fresh request
        self.assertEqual(self.bun_calls(), 1)


class HandoverDuringBuild(WorkerHome):
    """The whole dispatcher: a task's wk-build is running when the leader hands over; the next leader adopts
    the task and its build, the worker gets the result, and the task is recorded once."""

    def setUp(self):
        super().setUp()
        base = os.path.dirname(self.work_dir)
        self.fakes = os.path.join(base, "fakes")
        os.makedirs(self.fakes)
        for name, src in (("ssh", FAKE_SSH), ("bun", HELD_BUN)):
            p = os.path.join(self.fakes, name)
            with open(p, "w") as fh:
                fh.write(src.replace("@DIR@", self.fakes))
            os.chmod(p, 0o755)
        with open(self.fake_claude, "w") as fh:
            fh.write(FAKE_CLAUDE_BUILD.replace("@LOG@", repr(self.claude_log))
                     .replace("@WK_BUILD@", repr(os.path.join(BIN, "wk-build"))))
        extra = dict(SW_SSH=os.path.join(self.fakes, "ssh"), SW_BUN=os.path.join(self.fakes, "bun"),
                     SW_BROKER_POLL_SECONDS="0.1", SW_REMOTE_CHECK=os.path.join(self.fakes, "remote-check-cli.ts"), SW_POLL_SECONDS="0.5", SW_SYNC_SECONDS="0.3")
        self.env.update(extra)
        os.environ.update(extra)
        self.fake = self.systemd["SW_FAKE_SYSTEMD_DIR"]
        self.addCleanup(stop_fake_units, self.fake)
        self.git("-C", self.repo, "remote", "add", "origin", "https://github.com/acme/wallet.git")
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="Run the checks on the builder please.", ts=self.ts))
        self.render()

    def events(self, name):
        return [e for e in self.worker_log() if e["event"] == name]

    def test_a_build_running_during_a_handover_survives_it(self):
        self.queue(self.task(self.ts))
        p = subprocess.Popen([sys.executable, "-B", DISPATCH], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        unit_dir = os.path.join(self.state, "builds", TID)
        self.assertTrue(wait_for(lambda: os.path.exists(broker.build_record_path(unit_dir, 1))
                                 and os.path.exists(os.path.join(self.fakes, "bun-pid")), 60),
                        "the build never started")
        with open(os.path.join(self.fakes, "bun-pid")) as fh:
            bun = int(fh.read())

        p.send_signal(signal.SIGUSR1)
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("handed over 1 running task(s)", out)
        self.assertTrue(alive(bun))                              # the build kept running
        resdir = os.path.join(self.home, ".signal-worker-ro", "tasks", TID, "builds")
        self.assertFalse(os.path.exists(os.path.join(resdir, "1.json")))
        self.assertTrue(os.path.exists(broker.build_record_path(unit_dir, 1)))
        self.assertEqual(len(self.events("build-handed-over")), 1)
        self.assertFalse(self.events("build"))

        q = subprocess.Popen([sys.executable, "-B", DISPATCH, "--once"], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: q.poll() is None and q.kill())
        self.assertTrue(wait_for(lambda: self.events("build-adopted"), 60), "the build was not adopted")
        open(os.path.join(self.fakes, "release"), "w").close()
        out, _ = q.communicate(timeout=120)
        self.assertEqual(q.returncode, 0, out)

        with open(os.path.join(self.claude_log, "wk-build")) as fh:
            r = json.load(fh)
        self.assertEqual(r["code"], 0, r)                        # the worker got the result
        self.assertIn("all 12 tests passed", r["out"])
        with open(os.path.join(self.fakes, "bun-calls")) as fh:
            self.assertEqual(len(fh.read().splitlines()), 1)     # remote-check ran once
        builds = self.events("build")
        self.assertEqual([(e["status"], e["exit"], e["run_id"], e.get("adopted")) for e in builds],
                         [("passed", 0, "RUN-7", True)])
        md = self.outcome("done", TID)
        self.assertIn("- status: done", md)
        self.assertIn("passed, exit 0, run RUN-7", md)
        self.assertEqual(len(self.events("finish")), 1)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".signal-worker-builds", TID)))
        self.assertFalse(os.path.exists(unit_dir))


if __name__ == "__main__":
    unittest.main()
