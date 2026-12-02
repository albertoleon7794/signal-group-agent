"""The dispatcher end to end (2026-11-29 proposal 1.1, 1.2 and section 2): status.json and the run
record, the config-stale exit (it drains, records the reason and counts as a harness interruption),
the one requeue on the same approval that continues in the kept worktree, the owner stop that does
not requeue, and the requeue of an orphan after a crash. A fake claude in a temp HOME, as in the
other worker tests; nothing touches the real dirs."""
import json, os, signal, subprocess, sys, time

from common import OWNER, direct_msg
from test_worker_cancel import Harness
from worker_common import DISPATCH, REPO, WorkerHome

sys.path.insert(0, os.path.join(REPO, "worker"))
import heartbeat  # noqa: E402
import interrupts  # noqa: E402

A = "T20261129010101-aaaaaa"


class Base(Harness, WorkerHome):
    def setUp(self):
        super().setUp()
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="fix the docs", ts=self.ts))
        self.render()
        self.env.update(SW_STOP_WRAPUP_SECONDS="2", SW_POLL_SECONDS="0.3", SW_HEARTBEAT_SECONDS="0.2",
                        SW_STOP_EXIT_GRACE_SECONDS="5")

    def wt(self, tid):
        return os.path.join(self.work_dir, ".wk-worktrees", "wallet", tid)

    def status(self, where="data"):
        return heartbeat.read_json(os.path.join(self.data if where == "data" else self.state, "status.json"))

    def events(self):
        d = os.path.join(self.data, "tasks", "events")
        out = []
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            with open(os.path.join(d, n)) as fh:
                out.append(json.load(fh)["text"])
        return out

    def retries(self):
        d = os.path.join(self.state, "retry-queue")
        out = []
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            if n.endswith(".json"):
                with open(os.path.join(d, n)) as fh:
                    out.append(json.load(fh))
        return out

    def serve(self):
        """The dispatcher in its normal (watching) mode."""
        p = subprocess.Popen([sys.executable, "-B", DISPATCH], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return p

    def held_run(self):
        """Queue A, start the dispatcher, and wait until its worker runs (held) with an uncommitted file
        in its worktree, so the worktree is kept when the run ends."""
        self.flag("hold")
        self.queue(self.task(self.ts, tid=A))
        p = self.serve()
        self.assertTrue(self.wait_for(lambda: self.started() == [A]), self.runs())
        with open(os.path.join(self.wt(A), "work-in-progress.txt"), "w") as fh:
            fh.write("half done\n")
        return p


class Heartbeat(Base):
    def test_a_once_run_writes_both_status_files_and_the_run_record(self):
        self.dispatch()
        for where in ("data", "state"):
            st = self.status(where)
            self.assertEqual(st["state"], "stopped")
            self.assertEqual(st["stop_reason"], "exit")
            self.assertIn("--once pass finished", st["stop_detail"])
            for k in ("pid", "started_at", "harness_commit", "config_applied", "running", "queue", "held",
                      "merge_trains", "retry_queue", "updated_at"):
                self.assertIn(k, st)
        self.assertFalse(self.status()["systemd"])
        run = heartbeat.read_json(os.path.join(self.state, "dispatcher-run.json"))
        self.assertEqual((run["state"], run["stop_reason"]), ("stopped", "exit"))
        stop = [e for e in self.worker_log() if e["event"] == "dispatcher-stop"][-1]
        self.assertEqual(stop["reason"], "exit")
        self.assertEqual(self.events(), [])                  # --once runs are quiet

    def test_the_heartbeat_lists_a_running_task(self):
        p = self.held_run()
        self.assertTrue(self.wait_for(lambda: (self.status() or {}).get("running")))
        r = self.status()["running"][0]
        self.assertEqual((r["id"], r["repo"], r["worktree"]), (A, "wallet", self.wt(A)))
        self.assertIsNotNone(r["last_output"])
        self.assertTrue(any("DISPATCHER STARTED" in e for e in self.events()), self.events())
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=120)
        self.assertEqual(self.status("state")["stop_reason"], "signal")


class ConfigStale(Base):
    def test_a_config_stale_exit_drains_records_the_reason_and_requeues(self):
        p = self.held_run()
        self.set_worker(timeout_minutes=99)               # the hand edit: the rendered settings are now stale
        out, err = p.communicate(timeout=120)
        self.assertEqual(p.returncode, 1, out + err)
        self.assertIn("do not match config.json worker", err)
        stop = [e for e in self.worker_log() if e["event"] == "dispatcher-stop"][-1]
        self.assertEqual(stop["reason"], "config_stale")
        self.assertIn("run worker/start.sh again", stop["detail"])
        self.assertTrue(any(e["event"] == "stop-time-up" and e["id"] == A for e in self.worker_log()))  # a wrap-up
        self.assertEqual(self.status("state")["stop_reason"], "config_stale")
        self.assertTrue(any("DISPATCHER STOPPED" in e and "config_stale" in e for e in self.events()), self.events())
        md = self.outcome("done", A)
        self.assertIn("## Requeued", md)
        self.assertIn("config_stale", md)
        (e,) = self.retries()
        self.assertEqual((e["kind"], e["of"], e["resume"]["worktree"]), ("interrupted", A, self.wt(A)))
        # The next start (settings rendered again) continues it in the kept worktree, on the same approval.
        self.render()
        os.remove(os.path.join(self.claude_log, "hold"))
        self.dispatch()
        new = e["tid"]
        md2 = self.outcome("done", new)
        self.assertIn("requeued after a harness interruption of " + A, md2)
        with open(os.path.join(self.claude_log, "cwd")) as fh:
            self.assertEqual(fh.read().strip(), self.wt(A))
        self.assertIn("[dispatcher] This run resumes task " + A, self.prompt())
        self.assertTrue(os.path.exists(os.path.join(self.wt(A), "work-in-progress.txt")))
        launched = [x for x in self.ledger() if x.get("owner_ts") == self.ts]
        self.assertEqual(len(launched), 1)                    # one approval, one ledger entry; the requeue is a retry
        self.assertTrue(any(x.get("retry") == new and x.get("kind") is None for x in self.ledger()) or
                        any(x.get("retry") == new for x in self.ledger()))


class OwnerStop(Base):
    def test_an_owner_stop_is_not_requeued(self):
        p = self.held_run()
        heartbeat.write_intent(os.path.join(self.state, "stop-intent.json"), "owner_stop", p.pid, "done for today")
        p.send_signal(signal.SIGTERM)
        out, err = p.communicate(timeout=120)
        self.assertEqual(p.returncode, 0, out + err)
        md = self.outcome("done", A)
        self.assertNotIn("## Requeued", md)
        self.assertIn("does not resume by itself", md)
        self.assertEqual(self.retries(), [])
        self.assertEqual(self.status("state")["stop_reason"], "owner_stop")
        self.assertTrue(any("owner stop ends the running tasks" in e for e in self.events()), self.events())

    def test_a_restart_intent_requeues_once_and_only_once(self):
        p = self.held_run()
        heartbeat.write_intent(os.path.join(self.state, "stop-intent.json"), "restart", p.pid, "stalled", "D1")
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=120)
        self.assertIn("## Requeued", self.outcome("done", A))
        self.assertEqual(self.status("state")["stop_reason"], "restart")
        (e,) = self.retries()
        p = self.serve()                                      # the requeue runs (still held) and is stopped again
        self.assertTrue(self.wait_for(lambda: len(self.started()) == 2), self.runs())   # in A's kept worktree
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=120)
        md = self.outcome("done", e["tid"])
        self.assertIn("## Not requeued", md)
        self.assertIn("already had its one automatic requeue", md)
        self.assertEqual(self.retries(), [])


class Crash(Base):
    def test_an_orphan_after_a_crash_is_requeued_into_its_kept_worktree(self):
        branch = f"worker/{A}-fix-docs"
        self.git("-C", self.repo, "worktree", "add", "-q", "-b", branch, self.wt(A))
        with open(os.path.join(self.wt(A), "wip.txt"), "w") as fh:
            fh.write("uncommitted\n")
        base = self.git("-C", self.repo, "rev-parse", "HEAD")
        task = self.task(self.ts, tid=A)
        os.makedirs(os.path.join(self.data, "tasks", "running"), exist_ok=True)
        with open(os.path.join(self.data, "tasks", "running", A + ".json"), "w") as fh:
            json.dump(task, fh)
        interrupts.save_job(self.state, {"tid": A, "task": task, "text": "fix the docs", "auth_ts": self.ts,
                                         "msg_ts": self.ts})
        with open(os.path.join(self.state, "ledger.jsonl"), "a") as fh:
            fh.write(json.dumps({"owner_ts": self.ts, "id": A, "at": "x"}) + "\n" + json.dumps({"launched": A}) + "\n")
        os.makedirs(self.data, exist_ok=True)
        with open(os.path.join(self.data, "worker.log"), "a") as fh:
            fh.write(json.dumps({"at": "2026-11-29T18:30:00Z", "event": "start", "id": A, "repo": "wallet",
                                 "branch": branch, "worktree": self.wt(A), "base": base}) + "\n")
        heartbeat.begin_run(os.path.join(self.state, "dispatcher-run.json"), 999999)   # never marked stopped
        self.env["SW_LIFECYCLE_EVENTS"] = "1"
        self.dispatch()
        md = self.outcome("done", A)
        self.assertIn("## Requeued", md)
        self.assertIn("(crash", md)
        self.assertIn("The job is requeued once", md)
        news = [t[:-3] for t in self.tasks("done") if t.endswith(".md") and t[:-3] != A]
        self.assertEqual(len(news), 1)
        with open(os.path.join(self.claude_log, "cwd")) as fh:
            self.assertEqual(fh.read().strip(), self.wt(A))
        self.assertIn("requeued after a harness interruption", self.outcome("done", news[0]))
        started = [e for e in self.events() if "DISPATCHER STARTED" in e]
        self.assertTrue(started and "The previous run ended: crash" in started[0], self.events())
        self.assertIn(A, started[0])

    def test_no_requeue_after_an_owner_stop(self):
        task = self.task(self.ts, tid=A)
        os.makedirs(os.path.join(self.data, "tasks", "running"), exist_ok=True)
        with open(os.path.join(self.data, "tasks", "running", A + ".json"), "w") as fh:
            json.dump(task, fh)
        interrupts.save_job(self.state, {"tid": A, "task": task, "text": "x", "auth_ts": self.ts, "msg_ts": self.ts})
        rr = os.path.join(self.state, "dispatcher-run.json")
        heartbeat.begin_run(rr, 999999)
        heartbeat.end_run(rr, 999999, "owner_stop", "owner stop: done")
        self.dispatch()
        self.assertNotIn("## Requeued", self.outcome("done", A))
        self.assertEqual(self.retries(), [])


if __name__ == "__main__":
    import unittest
    unittest.main()
