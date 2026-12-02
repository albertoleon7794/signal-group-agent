"""worker/supervisor.py: the agent's restart authority (2026-11-29 proposal, section 3), on a fake clock
with a fake systemctl, a fake start command and a fake process check. Temp dirs only; nothing here
runs systemctl, start.sh or touches a real dispatcher."""
import json, os, shutil, subprocess, sys, tempfile, unittest

from common import REPO

sys.path.insert(0, os.path.join(REPO, "worker"))
import heartbeat  # noqa: E402
import supervisor  # noqa: E402

T0 = 1_800_000_000.0
SUP = os.path.join(REPO, "worker", "supervisor.py")


class Fake:
    """systemctl and the start command: records calls, answers from `unit`."""

    def __init__(self):
        self.unit, self.calls, self.start_rc, self.after_start = "inactive", [], 0, "active"

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        if cmd[:3] == ["systemctl", "--user", "is-active"]:
            return subprocess.CompletedProcess(cmd, 0 if self.unit == "active" else 3, self.unit + "\n", "")
        if cmd[:3] == ["systemctl", "--user", "reset-failed"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:3] == ["systemctl", "--user", "stop"]:
            self.unit = "deactivating"
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[0] == "start":
            if self.start_rc == 0:
                self.unit = self.after_start
            return subprocess.CompletedProcess(cmd, self.start_rc, "rendered\n", "" if not self.start_rc else "boom")
        raise AssertionError(cmd)

    def did(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]


class Sup(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="sup-")
        self.addCleanup(shutil.rmtree, self.d, True)
        env = {"SIGNAL_AGENT_HOME": os.path.join(self.d, "agent"), "SW_STATE_DIR": os.path.join(self.d, "state"),
               "SW_SYSTEMCTL": "systemctl", "SW_SUPERVISOR_START": "start --systemd"}
        self.paths = supervisor.Paths(env)
        os.makedirs(self.paths.home)
        self.now = [T0]
        self.fake = Fake()
        self.live = set()
        self.sup = supervisor.Supervisor(self.paths, clock=lambda: self.now[0], run=self.fake,
                                         alive=lambda pid, start: pid in self.live)
        self.n = 0

    def status(self, age=10, pid=500, systemd=True, running=(), flags=None, commit="c1" * 20, **kw):
        st = dict({"pid": pid, "proc_start": 1, "updated_at": heartbeat.iso(self.now[0] - age), "state": "running",
                   "systemd": systemd, "running": list(running), "flags": flags or {},
                   "config_applied": {"commit": commit}}, **kw)
        heartbeat.write_json(self.paths.host_status, st)
        return st

    def applied(self, commit):
        with open(self.paths.applied, "w") as fh:
            fh.write(f"commit {commit}\nsource /x\n")

    def ask(self, action, reason="the heartbeat says DOWN", at=None):
        self.n += 1
        rid = f"D2026112912{self.n:04d}-abcdef"
        heartbeat.write_json(os.path.join(self.paths.requests, rid + ".json"),
                             {"id": rid, "action": action, "reason": reason, "at": at or heartbeat.iso(self.now[0])})
        return rid

    def result(self, rid):
        return heartbeat.read_json(os.path.join(self.paths.results, rid + ".json"))

    def events(self):
        d = os.path.join(self.paths.tasks, "events")
        out = []
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            with open(os.path.join(d, n)) as fh:
                out.append(json.load(fh)["text"])
        return out

    # ------------------------------------------------------------- start
    def test_start_only_when_down(self):
        self.status(age=10)
        self.live.add(500)
        rid = self.ask("start")
        self.sup.tick()
        self.assertEqual(self.result(rid)["decision"], "refused")
        self.assertIn("running", self.result(rid)["why"])
        self.assertEqual(self.fake.did("start"), [])
        self.assertFalse(os.path.exists(os.path.join(self.paths.requests, rid + ".json")))
        self.live.clear()
        self.fake.unit = "active"                         # the unit is up even though the pid is not ours
        rid = self.ask("start")
        self.sup.tick()
        self.assertEqual(self.result(rid)["decision"], "refused")
        self.assertTrue(any("REFUSED" in e for e in self.events()), self.events())

    def test_start_when_down_runs_start_sh_and_reports(self):
        self.status(age=600)                              # stale, and the process is gone
        rid = self.ask("start", "DISPATCHER DOWN for 10 min")
        self.sup.tick()
        r = self.result(rid)
        self.assertEqual((r["decision"], r["final"]), ("done", True))
        self.assertEqual(self.fake.did("start"), [["start", "--systemd"]])
        self.assertEqual(self.fake.did("systemctl", "--user", "reset-failed"),
                         [["systemctl", "--user", "reset-failed", "signal-worker"]])
        self.assertTrue(any("DISPATCHER START (request" in e for e in self.events()), self.events())
        self.assertTrue(any("DM the owner" in e for e in self.events()), self.events())
        log = self.sup.history()
        self.assertEqual((log[-1]["action"], log[-1]["decision"], log[-1]["reason"]),
                         ("start", "done", "DISPATCHER DOWN for 10 min"))

    def test_no_start_after_an_owner_stop(self):
        self.status(age=600, state="stopped", stop_reason="owner_stop")
        rid = self.ask("start")
        self.sup.tick()
        self.assertEqual(self.result(rid)["decision"], "refused")
        self.assertIn("owner stop", self.result(rid)["why"])
        self.assertEqual(self.fake.did("start"), [])

    def test_a_second_start_within_the_cooldown_is_refused(self):
        self.status(age=600)
        self.fake.start_rc = 1
        rid = self.ask("start")
        self.sup.tick()
        self.assertEqual(self.result(rid)["decision"], "failed")
        self.assertIn("exited 1", self.result(rid)["why"])
        self.assertTrue(any("START FAILED" in e for e in self.events()), self.events())
        self.now[0] += 60
        rid = self.ask("start")
        self.sup.tick()
        self.assertIn("tried 60 s ago", self.result(rid)["why"])
        self.now[0] += supervisor.START_COOLDOWN
        self.fake.start_rc = 0
        rid = self.ask("start")
        self.sup.tick()
        self.assertEqual(self.result(rid)["decision"], "done")

    # ------------------------------------------------------------- restart
    def running(self, **kw):
        self.live.add(500)
        self.fake.unit = "active"
        return self.status(**kw)

    def test_restart_needs_a_condition(self):
        self.running(age=10)
        self.applied("c1" * 20)
        rid = self.ask("restart", "it looks slow")
        self.sup.tick()
        self.assertEqual(self.result(rid)["decision"], "refused")
        self.assertIn("none of the restart conditions", self.result(rid)["why"])
        self.assertEqual(self.fake.did("systemctl", "--user", "stop"), [])

    def test_restart_needs_a_reason(self):
        self.running(age=300)
        rid = self.ask("restart", "")
        self.sup.tick()
        self.assertIn("needs --reason", self.result(rid)["why"])

    def test_restart_on_a_stale_heartbeat_drains_then_starts(self):
        self.running(age=300)
        rid = self.ask("restart", "heartbeat stale for 5 min")
        self.sup.tick()
        r = self.result(rid)
        self.assertEqual((r["decision"], r["final"]), ("accepted", False))
        self.assertIn("heartbeat is stale", r["why"])
        self.assertEqual(self.fake.did("systemctl", "--user", "stop"),
                         [["systemctl", "--user", "stop", "--no-block", "signal-worker"]])
        intent = heartbeat.read_json(self.paths.intent)
        self.assertEqual((intent["reason"], intent["pid"], intent["request"]), ("restart", 500, rid))
        self.assertTrue(any("drains" in e for e in self.events()), self.events())
        self.assertEqual(self.fake.did("start"), [])        # not yet: it is still stopping
        self.now[0] += 60
        self.sup.tick()
        self.assertEqual(self.fake.did("start"), [])
        self.live.clear()                                  # it drained and exited
        self.fake.unit = "inactive"
        self.now[0] += 60
        self.sup.tick()
        self.assertEqual(self.fake.did("start"), [["start", "--systemd"]])
        self.assertEqual(self.result(rid)["decision"], "done")
        self.assertTrue(any("DISPATCHER RESTARTED" in e for e in self.events()), self.events())
        self.assertEqual(self.sup.load_state().get("restart"), None)

    def test_restart_for_a_stalled_task(self):
        self.running(age=10, running=[{"id": "T1", "phase": "worker",
                                       "last_output": heartbeat.iso(T0 - 25 * 60)}])
        rid = self.ask("restart", "T1 silent for 25 min")
        self.sup.tick()
        self.assertEqual(self.result(rid)["decision"], "accepted")
        self.assertIn("task T1 is stalled", self.result(rid)["why"])

    def test_restart_when_the_applied_config_is_not_loaded(self):
        self.running(age=10, commit="c1" * 20)
        self.applied("c2" * 20)
        rid = self.ask("restart", "config applied")
        self.sup.tick()
        self.assertEqual(self.result(rid)["decision"], "accepted")
        self.assertIn("is applied but the dispatcher runs on", self.result(rid)["why"])

    def test_at_most_three_restarts_a_day(self):
        for i in range(3):
            self.running(age=300)
            rid = self.ask("restart", f"stale {i}")
            self.sup.tick()
            self.assertEqual(self.result(rid)["decision"], "accepted")
            self.live.clear()
            self.fake.unit = "inactive"
            self.now[0] += 60
            self.sup.tick()                                 # started again
            self.now[0] += 3600
        self.running(age=300)
        rid = self.ask("restart", "stale again")
        self.sup.tick()
        self.assertEqual(self.result(rid)["decision"], "refused")
        self.assertIn("3 restarts in the last 24 h", self.result(rid)["why"])
        self.now[0] += 86400
        rid = self.ask("restart", "stale next day")
        self.sup.tick()
        self.assertEqual(self.result(rid)["decision"], "accepted")

    def test_never_a_terminal_dispatcher(self):
        self.running(age=300, systemd=False)
        rid = self.ask("restart", "stale")
        self.sup.tick()
        self.assertIn("terminal", self.result(rid)["why"])
        self.assertEqual(self.fake.did("systemctl", "--user", "stop"), [])

    def test_restart_of_a_dead_dispatcher_is_refused(self):
        self.status(age=300)
        rid = self.ask("restart", "stale")
        self.sup.tick()
        self.assertIn("no live dispatcher", self.result(rid)["why"])
        self.assertTrue(any("task.py dispatcher start" in e for e in self.events()), self.events())

    def test_waits_while_a_merge_step_runs_then_refuses(self):
        self.running(age=300, flags={"merge_step": True})
        rid = self.ask("restart", "stale")
        self.sup.tick()
        r = self.result(rid)
        self.assertEqual((r["decision"], r["final"]), ("deferred", False))
        self.assertTrue(os.path.exists(os.path.join(self.paths.requests, rid + ".json")))   # kept for the next tick
        self.assertEqual(self.fake.did("systemctl", "--user", "stop"), [])
        self.running(age=300, flags={"merge_step": False})
        self.now[0] += 60
        self.sup.tick()
        self.assertEqual(self.result(rid)["decision"], "accepted")
        # and one that waits too long
        self.live.clear()
        self.fake.unit = "inactive"
        self.sup.tick()
        self.now[0] += 600
        self.running(age=300, flags={"merge_step": True})
        rid = self.ask("restart", "stale", at=heartbeat.iso(self.now[0]))
        self.now[0] += supervisor.DEFER_MAX + 1
        self.running(age=300, flags={"merge_step": True})
        self.sup.tick()
        self.assertEqual(self.result(rid)["decision"], "refused")

    def test_a_restart_that_never_stops_is_reported_and_dropped(self):
        self.running(age=300)
        rid = self.ask("restart", "stale")
        self.sup.tick()
        self.now[0] += supervisor.STOP_WAIT + 1
        self.sup.tick()
        self.assertEqual(self.result(rid)["decision"], "failed")
        self.assertTrue(any("RESTART STALLED" in e for e in self.events()), self.events())
        self.assertEqual(self.fake.did("start"), [])
        self.assertFalse(any("kill" in " ".join(c) for c in self.fake.calls))   # never a kill

    def test_malformed_requests_are_refused_and_removed(self):
        os.makedirs(self.paths.requests, exist_ok=True)
        bad = os.path.join(self.paths.requests, "D20261129120000-abcdef.json")
        with open(bad, "w") as fh:
            json.dump({"id": "D20261129120000-abcdef", "action": "apply-config"}, fh)
        with open(os.path.join(self.paths.requests, "x.json"), "w") as fh:
            fh.write("{")
        self.sup.tick()
        self.assertEqual(os.listdir(self.paths.requests), [])
        self.assertEqual([e["decision"] for e in self.sup.history()], ["refused", "refused"])

    def test_owner_stop_writes_the_intent(self):
        self.running(age=10)
        ok, how = self.sup.owner_stop("done for today")
        self.assertTrue(ok)
        self.assertIn("systemctl --user stop --no-block", how)
        self.assertEqual(heartbeat.read_json(self.paths.intent)["reason"], "owner_stop")
        self.assertTrue(any("OWNER STOP" in e for e in self.events()), self.events())
        self.live.clear()
        self.assertFalse(self.sup.owner_stop("again")[0])


class Cli(unittest.TestCase):
    """The command line, end to end, with a fake systemctl and start command on PATH-free absolute paths."""

    def test_tick_answers_a_start_request(self):
        d = tempfile.mkdtemp(prefix="supcli-")
        self.addCleanup(shutil.rmtree, d, True)
        log = os.path.join(d, "calls")
        for name, body in (("systemctl", f'echo "systemctl $*" >> {log}; echo inactive; exit 3'),
                           ("start", f'echo "start $*" >> {log}; exit 0')):
            with open(os.path.join(d, name), "w") as fh:
                fh.write("#!/bin/sh\n" + body + "\n")
            os.chmod(os.path.join(d, name), 0o755)
        env = dict(os.environ, HOME=os.path.join(d, "home"), SIGNAL_AGENT_HOME=os.path.join(d, "agent"),
                   SW_STATE_DIR=os.path.join(d, "state"), SW_SYSTEMCTL=os.path.join(d, "systemctl"),
                   SW_SUPERVISOR_START=os.path.join(d, "start") + " --systemd")
        env.pop("SIGNAL_AGENT_DATA", None)
        req = os.path.join(d, "agent-data", "tasks", "dispatcher-requests")
        os.makedirs(req)
        with open(os.path.join(req, "D20261129120000-abcdef.json"), "w") as fh:
            json.dump({"id": "D20261129120000-abcdef", "action": "start", "reason": "down"}, fh)
        r = subprocess.run([sys.executable, "-B", SUP, "tick"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("start: failed", r.stdout)            # the fake unit stays inactive after the start
        with open(log) as fh:
            calls = fh.read()
        self.assertIn("start --systemd", calls)
        self.assertIn("systemctl --user is-active signal-worker", calls)
        r = subprocess.run([sys.executable, "-B", SUP, "status"], env=env, capture_output=True, text=True, timeout=60)
        self.assertIn("pending restart: none", r.stdout)
        r = subprocess.run([sys.executable, "-B", SUP, "stop"], env=env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)                 # --owner is required


if __name__ == "__main__":
    unittest.main()
