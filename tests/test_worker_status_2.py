"""Worker status, the rest of section 1 (2026-11-29 proposal items 1.3 to 1.6): the stall alarm
(TASK STALLED, once per episode, worker.stall_minutes, one definition for the supervisor), the live
task log (tasks/logs/<id>.log, redacted, rotated, pruned; task.py tail), waiting-for-prs logged only
on a change plus an hourly reminder, and CONFIG DRIFT (the installed config.json no longer the one
config.applied records). Temp HOME and fixtures only; the worker is the fake claude."""
import hashlib, json, os, shutil, subprocess, sys, tempfile, time, unittest

from common import REPO, AgentHome
from common import OWNER, direct_msg
from test_worker_dispatch import load_dispatch
from worker_common import WorkerHome

sys.path.insert(0, os.path.join(REPO, "worker"))
sys.path.insert(0, os.path.join(REPO, "worker", "hooks"))
sys.path.insert(0, os.path.join(REPO, "scripts"))
import heartbeat  # noqa: E402
import tasklog  # noqa: E402
import workercfg  # noqa: E402

T0 = 1_800_000_000.0
TID = "T20261129120000-abc123"
FAKE_GH_TOKEN = "ghp_" + "Fake0Token1For2Tests3Only4Abcdefgh"      # an obviously fake token shape
FAKE_SECRET = "s3cr3t-value-of-the-run-0123456789"


def iso(t):
    return heartbeat.iso(t)


def rd(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def run_row(tid="T1", phase="worker", quiet_min=0, now=T0, **kw):
    return dict({"id": tid, "repo": "wallet", "phase": phase, "branch": "worker/x",
                 "last_output": iso(now - quiet_min * 60)}, **kw)


class Tmp(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ws2-")
        self.addCleanup(shutil.rmtree, self.d, True)

    def p(self, *n):
        return os.path.join(self.d, *n)


# ------------------------------------------------------------------ 1.3 the stall alarm

class StallAlarm(unittest.TestCase):
    def setUp(self):
        self.out = []
        self.a = heartbeat.Alarms(self.out.append)

    def st(self, rows, **kw):
        return dict({"state": "running", "running": rows}, **kw)

    def test_stall_minutes_from_the_status(self):
        st = self.st([run_row("A", quiet_min=12), run_row("B", quiet_min=8)], stall_minutes=10)
        self.assertEqual(heartbeat.stall_minutes(st), 10)
        self.assertEqual(heartbeat.stalled(st, T0), [("A", 12)])
        self.assertEqual(heartbeat.stalled(st, T0, minutes=5), [("A", 12), ("B", 8)])   # an explicit one wins
        self.assertEqual(heartbeat.stall_minutes({"stall_minutes": True}), heartbeat.STALL_MINUTES)
        self.assertEqual(heartbeat.stall_minutes(None), 20)

    def test_once_per_episode_then_cleared(self):
        self.a.check(self.st([run_row("A", quiet_min=21)]), T0)
        self.a.check(self.st([run_row("A", quiet_min=22)], ), T0 + 60)
        self.a.check(self.st([run_row("A", quiet_min=30)]), T0 + 9 * 60)
        self.assertEqual(len(self.out), 1)
        self.assertTrue(self.out[0].startswith("TASK STALLED A: no worker output for 21 min (the alarm is at 20 min)"))
        self.assertIn("task.py tail A", self.out[0])
        self.a.check(self.st([run_row("A", quiet_min=0, now=T0 + 600)]), T0 + 600)
        self.assertTrue(self.out[1].startswith("TASK STALL CLEARED A: worker output again after 31 min"))
        self.a.check(self.st([run_row("A", quiet_min=25, now=T0 + 3000)]), T0 + 3000)   # a second episode
        self.assertEqual(sum(o.startswith("TASK STALLED A") for o in self.out), 2)

    def test_ended_when_the_task_leaves(self):
        self.a.check(self.st([run_row("A", quiet_min=25), run_row("B", quiet_min=25)]), T0)
        self.a.check(self.st([run_row("B", phase="finishing", quiet_min=26)]), T0 + 60)
        self.assertIn("TASK STALL ENDED A: it is no longer running", self.out[2])
        self.assertIn("TASK STALL ENDED B: it left the worker phase (finishing)", self.out[3])

    def test_threshold_follows_the_config_and_stopped_is_quiet(self):
        self.a.check(self.st([run_row("A", quiet_min=12)], stall_minutes=10), T0)
        self.assertIn("the alarm is at 10 min", self.out[0])
        self.a.check({"state": "stopped", "running": [run_row("B", quiet_min=99)]}, T0)
        self.assertEqual(len(self.out), 1)

    def test_supervisor_uses_the_same_definition(self):
        import supervisor
        sup = supervisor.Supervisor(paths=supervisor.Paths(env={"SIGNAL_AGENT_HOME": tempfile.gettempdir() + "/nohome",
                                                                "SW_STATE_DIR": tempfile.gettempdir() + "/nostate"}),
                                    alive=lambda *a: True)
        st = self.st([run_row("A", quiet_min=12)], stall_minutes=10, updated_at=iso(T0))
        self.assertEqual(len(sup.conditions(st, T0)), 1)
        self.assertIn("alarm is at 10 min", sup.conditions(st, T0)[0])
        st["stall_minutes"] = 15
        self.assertEqual(sup.conditions(st, T0), [])


class StallConfig(unittest.TestCase):
    def test_worker_stall_minutes(self):
        w, problems = workercfg.parse({"worker": {"repos": {}, "stall_minutes": 45}})
        self.assertEqual(problems, [])
        self.assertEqual(w["stall_minutes"], 45.0)
        for bad in (2, 2000, "20", True):
            _w, problems = workercfg.parse({"worker": {"repos": {}, "stall_minutes": bad}})
            self.assertTrue(any("stall_minutes" in p for p in problems), bad)
        self.assertEqual(workercfg.DEFAULTS["stall_minutes"], 20.0)


# ------------------------------------------------------------------ 1.4 the live task log

class Redact(unittest.TestCase):
    def test_secrets_never_reach_the_log(self):
        text = (f"GH_TOKEN={FAKE_SECRET}\nfound {FAKE_GH_TOKEN} in env\napi_key = Zq8vN3xW7pL2mK9rT4yB6hJ1\n"
                "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAB3NzaC1yc2EAAAA\n-----END OPENSSH PRIVATE KEY-----\n"
                "commit abc1234def5678 is fine; token = <your-token-here>")
        out = tasklog.redact(text, [FAKE_SECRET])
        for s in (FAKE_SECRET, FAKE_GH_TOKEN, "Zq8vN3xW7pL2mK9rT4yB6hJ1", "AAAAB3NzaC1yc2EAAAA"):
            self.assertNotIn(s, out)
        self.assertIn("commit abc1234def5678 is fine", out)
        self.assertIn("<your-token-here>", out)                        # a placeholder stays
        self.assertIn("[REDACTED private key block]", out)


class Log(Tmp):
    def stream(self):
        ev = [{"type": "system", "subtype": "init", "model": "opus", "cwd": "/wt"},
              {"type": "assistant", "message": {"content": [{"type": "text", "text": "Reading the README."},
                                                           {"type": "tool_use", "name": "Bash",
                                                            "input": {"command": "cat   README.md"}}]}},
              {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x" * 5000}]}},
              {"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True,
                                                        "content": [{"type": "text", "text": "denied " + FAKE_GH_TOKEN}]}]}},
              {"type": "result", "subtype": "success", "num_turns": 3, "duration_ms": 61000,
               "result": "Changed README. Tests: 3 passed."}]
        return [json.dumps(e).encode() + b"\n" for e in ev]

    def test_render_and_report(self):
        lg = tasklog.TaskLog(self.p("logs", TID + ".log"), secrets=[FAKE_SECRET], clock=lambda: T0)
        for line in self.stream():
            lg.feed(line)
        lg.close()
        self.assertEqual(lg.report(), "Changed README. Tests: 3 passed.\n")
        text = rd(self.p("logs", TID + ".log"))
        self.assertIn("session: started (model opus, cwd /wt)", text)
        self.assertIn("assistant: Reading the README.", text)
        self.assertIn("tool: Bash: cat README.md", text)
        self.assertIn("more characters)", text)                        # a tool result is cut
        self.assertLess(len(text), 2000)
        self.assertIn("error: denied [REDACTED]", text)
        self.assertNotIn(FAKE_GH_TOKEN, text)
        self.assertIn("finished: success, 3 turns, 61 s", text)
        self.assertEqual(os.stat(self.p("logs", TID + ".log")).st_mode & 0o777, 0o640)
        self.assertEqual(os.stat(self.p("logs")).st_mode & 0o777 & ~0o002, 0o750 & ~0o002)

    def test_plain_text_is_the_report(self):
        lg = tasklog.TaskLog(self.p("x.log"))
        lg.feed(b"plain line one\n")
        lg.feed(b'{"not": "an event"}\n')
        lg.close()
        self.assertEqual(lg.report(), 'plain line one\n{"not": "an event"}\n')

    def test_rotation_keeps_the_newest(self):
        lg = tasklog.TaskLog(self.p(TID + ".log"), cap=400)
        for i in range(30):
            lg.write("output", f"line {i:02d} " + "y" * 20)
        lg.close()
        cur = rd(self.p(TID + ".log"))
        self.assertIn("line 29", cur)
        self.assertIn("log rotated", cur)
        self.assertTrue(os.path.exists(self.p(TID + ".log.1")))
        self.assertLessEqual(os.path.getsize(self.p(TID + ".log")), 400 + 100)

    def test_prune_keeps_recent_and_running(self):
        names = ["T20261101000000-aaaaaa.log", "T20261101000000-aaaaaa.log.1", "T20261102000000-fedcba.log",
                 "T20261128000000-cccccc.log", "notes.txt"]
        for n in names:
            open(self.p(n), "w").close()
        old = T0 - 20 * 86400
        for n in names[:3] + ["notes.txt"]:
            os.utime(self.p(n), (old, old))
        os.utime(self.p(names[3]), (T0, T0))
        gone = tasklog.prune(self.d, running={"T20261102000000-fedcba"}, now=T0)
        self.assertEqual(gone, names[:2])
        self.assertEqual(sorted(os.listdir(self.d)), sorted(names[2:]))


class TailCli(AgentHome):
    def test_tail(self):
        d = self.dpath(os.path.join("tasks", "logs"))
        os.makedirs(d)
        with open(os.path.join(d, TID + ".log.1"), "w") as fh:
            fh.write("".join(f"old {i}\n" for i in range(3)))
        with open(os.path.join(d, TID + ".log"), "w") as fh:
            fh.write("".join(f"new {i}\n" for i in range(5)))
        run = lambda *a: subprocess.run([sys.executable, "-B", self.path("task.py"), *a], env=self.env,  # noqa: E731
                                        capture_output=True, text=True, timeout=60)
        self.assertEqual(run("tail", TID, "-n", "2").stdout, "new 3\nnew 4\n")
        self.assertEqual(run("tail", TID, "-n", "6").stdout.splitlines(), ["old 2"] + [f"new {i}" for i in range(5)])
        r = run("tail", "T20261129120000-ffffff")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no log for", r.stderr)
        self.assertEqual(run("tail", "../../etc/passwd").returncode, 2)


class LiveLog(WorkerHome):
    """The dispatcher end to end: the worker's stream-json goes to the live log and the report."""

    def test_run_writes_the_live_log(self):
        self.render()
        ev = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "Working."},
                                                           {"type": "tool_use", "name": "Bash",
                                                            "input": {"command": "echo " + FAKE_GH_TOKEN}}]}},
              {"type": "result", "subtype": "success", "num_turns": 1, "duration_ms": 1000,
               "result": "Changed README. Branch worker/x."}]
        with open(os.path.join(self.claude_log, "stream"), "w") as fh:
            fh.write("".join(json.dumps(e) + "\n" for e in ev))
        ts = self.now()
        self.write_messages(direct_msg(OWNER, text="Please fix the README typo.", ts=ts))
        self.queue(self.task(ts, tid=TID))
        self.dispatch()
        args = rd(os.path.join(self.claude_log, "args")).split("\n")
        self.assertIn("stream-json", args)
        self.assertIn("--verbose", args)
        log = rd(os.path.join(self.data, "tasks", "logs", TID + ".log"))
        self.assertIn("dispatcher: run started", log)
        self.assertIn("assistant: Working.", log)
        self.assertIn("dispatcher: run ended", log)
        self.assertNotIn(FAKE_GH_TOKEN, log)
        md = self.outcome("done", TID)
        self.assertIn("Changed README. Branch worker/x.", md)
        self.assertNotIn('"type"', md)                                 # the report, not the raw stream


class KilledRunKeepsItsLog(WorkerHome):
    def test_interrupted_run_has_a_record(self):
        self.render()
        d = load_dispatch()
        d.log = lambda *a, **k: None
        d.KILL_GRACE = 1
        with open(os.path.join(self.claude_log, "hold"), "w"):
            pass
        os.makedirs(d.task_dir(TID), exist_ok=True)
        wt = os.path.join(self.dir, "wt")
        os.makedirs(wt, exist_ok=True)
        status, *_ = d.run_worker(TID, wt, "prompt", 1, wrapup_s=0)
        self.assertEqual(status, "timeout")
        log = rd(os.path.join(self.data, "tasks", "logs", TID + ".log"))
        self.assertIn("run started", log)
        self.assertIn("run ended", log)
        self.assertIn("timeout", log)

    def test_activity_is_the_log_mtime(self):
        d = load_dispatch()
        lp = os.path.join(d.TASK_LOGS, TID + ".log")
        os.makedirs(d.TASK_LOGS, exist_ok=True)
        open(lp, "w").close()
        t0 = float(int(time.time()) - 3600)
        os.utime(lp, (t0, t0))
        wt = os.path.join(self.dir, "wt2")
        os.makedirs(wt)
        open(os.path.join(wt, "newer.txt"), "w").close()          # a worktree change is not output now
        snap = d.status_snapshot({TID: {"repo": "wallet", "phase": "worker", "worktree": wt}}, t0 + 60)
        self.assertEqual(snap["running"][0]["last_output"], iso(t0))
        self.assertEqual(snap["running"][0]["log"], lp)
        self.assertEqual(snap["stall_minutes"], 20.0)
        os.unlink(lp)                                             # no log (a run from before): the fallback
        snap = d.status_snapshot({TID: {"repo": "wallet", "phase": "worker", "worktree": wt}}, time.time())
        self.assertGreater(heartbeat.parse_iso(snap["running"][0]["last_output"]), t0 + 60)
        self.assertIsNone(snap["running"][0]["log"])


# ------------------------------------------------------------------ 1.5 waiting-for-prs

class WaitingForPrs(WorkerHome):
    def test_logged_on_change_and_hourly(self):
        d = load_dispatch()
        got = []
        d.log = lambda ev, **kw: got.append(dict(kw, event=ev))
        t = {"id": TID}
        self.assertTrue(d.note_waiting(t, [7], {7: "OPEN"}, now=T0))
        for i in range(1, 130):
            d.note_waiting(t, [7], {7: "OPEN"}, now=T0 + i * 30)
        self.assertEqual(len(got), 2)                                 # the first, then one reminder at the hour
        self.assertTrue(got[1].get("reminder"))
        d.note_waiting(t, [7], {7: None}, now=T0 + 3900)    # the state changed: logged at once
        self.assertEqual(len(got), 3)
        # A backlog part gets a new task id every pass: keyed by backlog and part.
        for i in range(10):
            d.note_waiting({"id": f"T2026112912000{i}-abcdef", "backlog": "B1", "part": 2}, [8], {8: "OPEN"},
                           now=T0 + i * 30)
        self.assertEqual(len(got), 4)
        self.assertEqual(got[3]["backlog"], "B1")


# ------------------------------------------------------------------ 1.6 config drift

class Drift(Tmp):
    def write(self, text, applied_sum=None, commit="c1" * 20):
        with open(self.p("config.json"), "w") as fh:
            fh.write(text)
        s = applied_sum or hashlib.sha256(text.encode()).hexdigest()
        with open(self.p("config.applied"), "w") as fh:
            fh.write(f"commit {commit}\nsource /x\napplied 2026-11-29T10:00:00Z by dev\nsha256 {s}\n")

    def test_drift(self):
        self.write('{"a": 1}\n')
        self.assertIsNone(heartbeat.config_drift(self.p("config.json"), self.p("config.applied")))
        with open(self.p("config.json"), "a") as fh:
            fh.write(" ")
        d = heartbeat.config_drift(self.p("config.json"), self.p("config.applied"))
        self.assertIn("hand edit", d["why"])
        self.assertIn("c1c1c1c1c1c1", d["why"])
        os.unlink(self.p("config.applied"))                            # nothing applied: nothing to drift from
        self.assertIsNone(heartbeat.config_drift(self.p("config.json"), self.p("config.applied")))

    def test_events_on_change(self):
        out = []
        a = heartbeat.Alarms(out.append)
        st = {"state": "running", "running": [], "config_drift": {"why": "w1", "installed_sha256": "a",
                                                                  "recorded_sha256": "r"}}
        a.check(st, T0)
        a.check(st, T0 + 30)
        self.assertEqual(out, ["CONFIG DRIFT: w1 (task.py health). DM the owner"])
        st["config_drift"] = dict(st["config_drift"], installed_sha256="b", why="w2")
        a.check(st, T0 + 60)
        self.assertEqual(out[-1], "CONFIG DRIFT: w2 (task.py health). DM the owner")
        st["config_drift"] = None
        a.check(st, T0 + 90)
        self.assertTrue(out[-1].startswith("CONFIG DRIFT CLEARED"))
        self.assertEqual(len(out), 3)


class DriftAtStart(WorkerHome):
    def test_start_event_and_health(self):
        self.render()
        with open(self.path("config.json"), "rb") as fh:
            s = hashlib.sha256(fh.read()).hexdigest()
        with open(self.path("config.applied"), "w") as fh:
            fh.write(f"commit {'c1' * 20}\nsha256 {'0' * 64 if s != '0' * 64 else '1' * 64}\n")
        self.env["SW_LIFECYCLE_EVENTS"] = "1"
        self.dispatch()
        ev = os.path.join(self.data, "tasks", "events")
        texts = [json.loads(rd(os.path.join(ev, n)))["text"] for n in os.listdir(ev)]
        self.assertTrue(any(t.startswith("CONFIG DRIFT: the installed config.json was changed") for t in texts), texts)
        st = json.loads(rd(os.path.join(self.data, "status.json")))
        self.assertIn("hand edit", st["config_drift"]["why"])
        st.update(state="running", updated_at=iso(time.time()))
        with open(os.path.join(self.data, "status.json"), "w") as fh:
            json.dump(st, fh)
        out = subprocess.run([sys.executable, "-B", self.path("task.py"), "health"], env=self.env,
                             capture_output=True, text=True, timeout=60).stdout
        self.assertIn("CONFIG DRIFT: the installed config.json was changed", out)


if __name__ == "__main__":
    unittest.main()
