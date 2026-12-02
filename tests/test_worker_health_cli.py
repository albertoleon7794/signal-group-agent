"""task.py health, task.py dispatcher start|restart|result, and the DISPATCHER DOWN alarm in task.py
notify (second-watch.sh), all in the agent's sandboxed view: they read status.json from the data
dir and write request files the host supervisor answers. Temp agent home only."""
import json, os, subprocess, sys, time

from common import AgentHome


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class Cli(AgentHome):
    def run_task(self, *args, ok=True):
        r = subprocess.run([sys.executable, "-B", self.path("task.py"), *args], env=self.env, capture_output=True,
                           text=True, timeout=60)
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def beat(self, age=5, **kw):
        st = dict({"pid": 4242, "started_at": iso(time.time() - 3600), "updated_at": iso(time.time() - age),
                   "state": "running", "systemd": True, "harness_commit": "abc123def4567890",
                   "config_applied": {"commit": "c1" * 20}, "running": [], "queue": ["T20261129120000-aaaaaa"],
                   "held": [], "retry_queue": [], "merge_trains": [], "flags": {}}, **kw)
        with open(self.dpath("status.json"), "w") as fh:
            json.dump(st, fh)
        return st

    def requests(self):
        d = self.dpath(os.path.join("tasks", "dispatcher-requests"))
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def test_health_up(self):
        self.beat(running=[{"id": "T1", "repo": "wallet", "phase": "worker", "branch": "worker/x",
                            "last_output": iso(time.time() - 25 * 60), "worktree": "/w"}],
                  merge_trains=[{"backlog": "B1", "part": 1, "repo": "wallet", "pr": 7, "phase": "queued"}])
        with open(self.path("config.applied"), "w") as fh:
            fh.write("commit " + "c2" * 20 + "\n")
        out = self.run_task("health").stdout
        self.assertIn("dispatcher: UP", out)
        self.assertIn("pid 4242", out)
        self.assertIn("T1 wallet phase worker", out)
        self.assertIn("STALLED", out)
        self.assertIn("APPLIED BUT NOT LOADED", out)
        self.assertIn("merge train B1 part 1", out)
        self.assertIn("queued: 1", out)
        self.assertEqual(json.loads(self.run_task("health", "--json").stdout)["pid"], 4242)

    def test_health_shows_wip_cap_held_on_and_the_flow_meter(self):
        self.beat(held=["T2", "B1:0"], held_on={"T2": ["wallet#12"], "B1:0": ["WIP cap wallet"]},
                  wip={"cap": 5, "repos": {"wallet": {"open": 6, "as_of": iso(time.time())},
                                           "plugin": {"open": 1, "as_of": iso(time.time())}}},
                  flow={"day": "2026-11-29", "idle_s_today": 7200, "held_idle_s_today": 5400,
                        "blocking_today": {"wallet#12": 5400}, "idle_since": iso(time.time() - 600),
                        "held_since": iso(time.time() - 600), "held_on": ["wallet#12"]})
        out = self.run_task("health").stdout
        self.assertIn("held (--after-pr, a stacked base, the WIP, lane or area cap): 2 (T2 on wallet#12, B1:0 on WIP cap "
                      "wallet)", out)
        self.assertIn("open worker/ PRs vs worker.wip_cap 5: plugin 1/5", out)
        self.assertIn("wallet 6/5 AT CAP", out)
        self.assertIn("idle today (2026-11-29): 2.0 h, of which 1.5 h with approved work held (behind wallet#12 1.5 h)", out)
        self.beat(wip={"cap": 0, "repos": {}})
        self.assertIn("open worker/ PRs vs worker.wip_cap (off): not read yet", self.run_task("health").stdout)

    def test_health_lane_and_area_holds(self):
        """A-67: each lane or area hold, with its slices and what waits."""
        self.beat(lane_area={"lane_cap": 2, "area_cap": 0, "holds": {"lane cap wallet:L1": {
            "n": 2, "cap": 2, "slices": ["B1:1", "B2:3"], "waits": "backlog B3 part 1", "at": "2026-11-30T10:00:00Z"}}})
        out = self.run_task("health").stdout
        self.assertIn("lane cap 2, area cap (off): 1 hold(s)", out)
        self.assertIn("LANE CAP wallet:L1: 2/2 (B1:1, B2:3); backlog B3 part 1 waits (as of 2026-11-30T10:00:00Z)", out)

    def test_health_down_and_missing(self):
        self.assertIn("dispatcher: NONE", self.run_task("health").stdout)
        self.beat(age=300)
        self.assertRegex(self.run_task("health").stdout, r"dispatcher: DOWN - the heartbeat is 30[0-2] s old")
        self.beat(age=200, state="stopped", stopped_at=iso(time.time() - 200), stop_reason="config_stale",
                  stop_detail="the rendered worker settings ...")
        out = self.run_task("health").stdout
        self.assertIn("DOWN", out)
        self.assertIn("config_stale", out)

    def test_start_is_refused_here_while_the_heartbeat_is_up(self):
        self.beat(age=5)
        r = self.run_task("dispatcher", "start", "--wait", "0", ok=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("only for DISPATCHER DOWN", r.stderr)
        self.assertEqual(self.requests(), [])

    def test_start_request_when_down(self):
        self.beat(age=600)
        out = self.run_task("dispatcher", "start", "--reason", "down 10 min", "--wait", "0").stdout
        self.assertIn("DM the owner now", out)
        (n,) = self.requests()
        with open(self.dpath(os.path.join("tasks", "dispatcher-requests", n))) as fh:
            req = json.load(fh)
        self.assertEqual((req["action"], req["reason"], req["id"] + ".json"), ("start", "down 10 min", n))
        out_dir = self.dpath(os.path.join("tasks", "dispatcher-results"))
        os.makedirs(out_dir)
        with open(os.path.join(out_dir, n), "w") as fh:
            json.dump({"id": req["id"], "action": "start", "decision": "done", "why": "started", "final": True}, fh)
        out = self.run_task("dispatcher", "result", req["id"], "--wait", "0").stdout
        self.assertIn("start done - started", out)

    def test_restart_needs_a_reason(self):
        self.beat(age=5)
        r = self.run_task("dispatcher", "restart", "--wait", "0", ok=False)
        self.assertIn("needs --reason", r.stderr)
        self.run_task("dispatcher", "restart", "--reason", "T1 stalled 25 min", "--wait", "0")
        self.assertEqual(len(self.requests()), 1)

    def test_read_only_mode_writes_nothing(self):
        self.beat(age=600)
        self.env["SIGNAL_AGENT_READONLY"] = "1"
        r = self.run_task("dispatcher", "start", "--wait", "0", ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.requests(), [])

    def test_notify_raises_dispatcher_down_once_and_passes_dispatcher_events(self):
        self.beat(age=600)
        ev = self.dpath(os.path.join("tasks", "events"))
        os.makedirs(ev)
        with open(os.path.join(ev, "E20261129120000-abcdef.json"), "w") as fh:
            json.dump({"id": "E20261129120000-abcdef", "kind": "dispatcher", "at": "x",
                       "text": "DISPATCHER STOPPED: pid 1, reason config_stale: ..."}, fh)
        out = self.run_task("notify", "--interval", "0.01", "--passes", "3").stdout
        self.assertEqual(out.count("DISPATCHER DOWN:"), 1)
        self.assertIn("task.py dispatcher start", out)
        self.assertIn("\nDISPATCHER STOPPED: pid 1", "\n" + out)          # not prefixed WORKER EVENT
        self.beat(age=5)
        out = self.run_task("notify", "--interval", "0.01", "--passes", "2").stdout
        self.assertNotIn("DISPATCHER DOWN", out)

    def test_notify_is_silent_without_a_heartbeat_file(self):
        out = self.run_task("notify", "--interval", "0.01", "--passes", "1").stdout
        self.assertNotIn("DISPATCHER DOWN", out)


if __name__ == "__main__":
    import unittest
    unittest.main()
