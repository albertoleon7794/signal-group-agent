"""Stopping the dispatcher, and starting it again after it died. A running job stopped by Ctrl-C or
SIGTERM ends "interrupted" with the command to continue it (it never resumes by itself). A job left in
tasks/running/ by a dispatcher that died without cleanup is found at the next start and gets an
interrupted result too: its worktree is left as it is, and a backlog part counts as not done. A
thread waiting on CI after its run stops waiting when the dispatcher stops, and still writes its result."""
import json, os, signal, subprocess, time

from common import OWNER, direct_msg
from test_approved_msg import THUMBS
from test_worker_cancel import Harness
from test_worker_review_pass import PRWork
from test_worker_stage_a import TID
from worker_common import WorkerHome

A, B = "T20261127010101-aaaaaa", "T20261127010102-fedcba"
BID = "B20261127010101-abcdef"


class Stop(Harness):
    def stop_begun(self):
        try:
            return any(e.get("event") == "stop-requested" for e in self.worker_log())
        except (OSError, ValueError):                         # not there yet, or a line half written
            return False

    def stop(self, p, now=True):
        """SIGTERM the dispatcher once the worker runs; return how long it took to exit. `now`: a second
        SIGTERM once the graceful stop has begun, which stops everything at once (test_worker_stop)."""
        t0 = time.monotonic()
        p.send_signal(signal.SIGTERM)
        if now:
            self.assertTrue(self.wait_for(self.stop_begun, timeout=30))
            p.send_signal(signal.SIGTERM)
        out, err = p.communicate(timeout=120)
        self.assertEqual(p.returncode, 0, out + err)
        return time.monotonic() - t0


class Interrupted(Stop, WorkerHome):
    def setUp(self):
        super().setUp()
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="fix the docs", ts=self.ts))
        self.render()

    def test_a_stopped_run_says_interrupted_with_the_continue_command(self):
        self.flag("hold")
        self.queue(self.task(self.ts, tid=A))
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: self.started() == [A]), self.runs())
        self.stop(p)
        md = self.outcome("done", A)
        self.assertIn("- status: interrupted", md)
        self.assertIn("## Interrupted", md)
        self.assertIn("The dispatcher was stopped", md)
        self.assertIn("uncommitted or unpushed", md)
        self.assertIn("The worktree line above says whether the worktree was kept", md)
        self.assertIn("The approval is used up", md)
        self.assertIn("is requeued once (see Requeued)", md)   # a harness stop keeps the approval (section 2)
        self.assertIn("## Requeued", md)
        self.assertRegex(md, rf"`task\.py submit --owner-ts <ts> --repo wallet --branch worker/{A}[^`]*`")
        self.assertIn("--approved-msg <ts>", md)
        self.assertLess(md.index("## Interrupted"), md.index("## Worker report"))
        self.assertEqual(self.tasks("running"), [])
        self.assertTrue(any(e.get("launched") == A for e in self.ledger()))


class InterruptedOnAPR(Stop, PRWork):
    def test_a_stopped_pr_run_continues_with_pr(self):
        self.github_full()
        self.flag("hold")
        self.queue({"id": TID, "approved_msg": self.approve(), "repo": "wallet", "pr": 7})
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: self.started() == [TID]), self.runs())
        self.stop(p)
        md = self.outcome("done", TID)
        self.assertIn("- status: interrupted", md)
        self.assertIn("`task.py submit --owner-ts <ts> --repo wallet --pr 7`", md)
        self.assertNotIn("CI after the push", md)

    def test_a_ci_wait_ends_promptly_when_the_dispatcher_stops(self):
        pending = [{"name": "unit", "state": "PENDING", "bucket": "pending", "link": "l"}]
        self.github_full(extra=[("pr checks 7 --repo acme/wallet", pending, 8)])
        self.env.update(SW_CI_WAIT_SECONDS="600", SW_CI_POLL_SECONDS="5", SW_STOP_WRAPUP_SECONDS="2")
        self.mode("commit", "push")
        self.queue({"id": TID, "approved_msg": self.approve(), "repo": "wallet", "pr": 7})
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: any(c["args"][:2] == ["pr", "checks"] for c in self.gh_calls()),
                                      timeout=90), self.gh_calls())
        took = self.stop(p, now=False)                        # the wrap-up window (2 s) ends the CI wait
        self.assertLess(took, 30)                             # not the 600 s CI wait
        md = self.outcome("done", TID)
        self.assertIn("- status: done", md)                   # the job itself finished
        self.assertIn("CI after the push", md)
        self.assertIn("cut short", md)
        self.assertIn("- unit: pending", md)
        self.assertIn("the dispatcher was stopping", md)
        self.assertIn("- standing approval: upkeep on PR #7", md)
        self.assertNotIn("## Interrupted", md)


class Orphans(Harness, WorkerHome):
    def setUp(self):
        super().setUp()
        self.render()
        self.running = os.path.join(self.data, "tasks", "running")
        os.makedirs(self.running)

    def orphan(self, tid, task, branch=None, wt=None, launched=True):
        with open(os.path.join(self.running, tid + ".json"), "w") as fh:
            json.dump(task, fh)
        if branch:
            with open(os.path.join(self.data, "worker.log"), "a") as fh:
                fh.write(json.dumps({"at": "2026-11-27T01:00:00Z", "event": "start", "id": tid, "repo": "wallet",
                                     "branch": branch, "worktree": wt, "base": "0123456789abcdef"}) + "\n")
        if launched:
            os.makedirs(self.state, exist_ok=True)
            with open(os.path.join(self.state, "ledger.jsonl"), "a") as fh:
                fh.write(json.dumps({"launched": tid, "at": "2026-11-27T01:00:01Z"}) + "\n")

    def test_an_orphan_becomes_an_interrupted_result(self):
        wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", A)
        os.makedirs(wt)
        with open(os.path.join(wt, "half-done.txt"), "w") as fh:
            fh.write("work in progress\n")
        self.orphan(A, {"id": A, "owner_ts": 111, "repo": "wallet"}, branch=f"worker/{A}-docs", wt=wt)
        self.orphan(B, {"id": B, "owner_ts": 222, "repo": "wallet", "pr": 7}, launched=False)
        out = self.dispatch()
        self.assertIn(f"{A}: interrupted", out)
        self.assertEqual(self.tasks("running"), [])
        self.assertIn(A + ".json", self.tasks("done"))
        md = self.outcome("done", A)
        self.assertIn("- status: interrupted", md)
        self.assertIn("- owner_ts: 111", md)
        self.assertIn(f"- branch: worker/{A}-docs", md)
        self.assertIn(f"- worktree: kept {wt} as it was", md)
        self.assertIn("## Interrupted", md)
        self.assertIn("crash, kill or reboot", md)
        self.assertIn("Nothing was cleaned up", md)
        self.assertIn("The approval is used up", md)
        self.assertIn(f"`task.py submit --owner-ts <ts> --repo wallet --branch worker/{A}-docs`", md)
        with open(os.path.join(wt, "half-done.txt")) as fh:           # untouched
            self.assertEqual(fh.read(), "work in progress\n")
        md = self.outcome("done", B)
        self.assertIn("probably still unused", md)
        self.assertIn("`task.py submit --owner-ts <ts> --repo wallet --pr 7`", md)
        self.assertIn("- worktree: unknown", md)
        ev = [e for e in self.worker_log() if e["event"] == "recovered-orphan"]
        self.assertEqual(sorted(e["id"] for e in ev), [A, B])
        self.assertIsNone(self.prompt())                      # nothing was run again

    def test_an_orphan_backlog_part_counts_as_not_done(self):
        os.makedirs(os.path.join(self.state, "backlogs"), exist_ok=True)
        with open(os.path.join(self.state, "backlogs", BID + ".json"), "w") as fh:
            json.dump({"id": BID, "approved_msg": 5, "state": "active", "expires_at": "2099-01-01T00:00:00Z",
                       "approval": {"approval_ts": 6, "kind": "reaction", "how": THUMBS, "owner": OWNER,
                                    "source": "ledger"}, "text": "x",
                       "parts": [{"n": 1, "repo": "wallet", "text": "x", "state": "running", "task": A},
                                 {"n": 2, "repo": "wallet", "text": "y", "state": "pending", "stack": True},
                                 {"n": 3, "repo": "wallet", "text": "z", "state": "pending"}]}, fh)
        self.orphan(A, {"id": A, "repo": "wallet", "approved_msg": 5, "backlog": BID, "part": 1},
                    branch=f"worker/{A}-x", wt=os.path.join(self.work_dir, ".wk-worktrees", "wallet", A))
        self.dispatch()
        md = self.outcome("done", A)
        self.assertIn("- status: interrupted", md)
        self.assertIn(f"- backlog: {BID} part 1", md)
        self.assertIn("is gone", md)
        with open(os.path.join(self.state, "backlogs", BID + ".json")) as fh:
            b = json.load(fh)
        self.assertEqual([p["state"] for p in b["parts"]], ["failed", "skipped", "done"])
        self.assertFalse(b["parts"][0]["pushed"])
        self.assertIn("did not finish and push (failed)", b["parts"][1]["reason"])
        self.assertEqual(len(self.started()), 1)              # only the independent part ran

    def leftover(self, tid, script="sleep 300", start=None):
        """A worker left running by a dead dispatcher, with a run record (B9.2) that names its unit and pid but
        carries no result context, so it is recovered (stopped, interrupted), never adopted. The fake
        systemctl does not know the unit, so the stop falls back to the process group."""
        p = subprocess.Popen(["sh", "-c", script], start_new_session=True)
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL))
        with open(f"/proc/{p.pid}/stat") as fh:
            real = int(fh.read().rsplit(")", 1)[1].split()[19])
        runs = os.path.join(self.state, "runs")
        os.makedirs(runs, exist_ok=True)
        with open(os.path.join(runs, tid + ".run.json"), "w") as fh:
            json.dump({"tid": tid, "unit": {"tid": tid, "unit": "wktask-" + tid, "pid": p.pid,
                                            "start": real if start is None else start}}, fh)
        return p

    def test_a_leftover_worker_is_stopped(self):
        self.env["SW_CANCEL_GRACE_SECONDS"] = "1"
        p = self.leftover(A)
        q = self.leftover(B, "trap '' TERM; sleep 300 & wait")   # ignores SIGTERM: SIGKILL
        self.orphan(A, {"id": A, "owner_ts": 111, "repo": "wallet"})
        self.orphan(B, {"id": B, "owner_ts": 222, "repo": "wallet"})
        self.dispatch()
        self.assertEqual(p.wait(timeout=10), -signal.SIGTERM)
        self.assertEqual(q.wait(timeout=10), -signal.SIGKILL)
        md = self.outcome("done", A)
        self.assertIn(f"- leftover worker: Its worker unit wktask-{A} was still running", md)
        self.assertIn("it was stopped now (SIGTERM)", md)
        self.assertIn("found it still listed as running when it next started. Its worker", md)
        self.assertIn("(SIGTERM, then SIGKILL after 1 s)", self.outcome("done", B))
        self.assertEqual(sorted(e["id"] for e in self.worker_log() if e["event"] == "orphan-worker-killed"), [A, B])
        self.assertEqual(os.listdir(os.path.join(self.state, "runs")), [])

    def test_a_reused_pid_is_left_alone(self):
        p = self.leftover(A, start=1)                         # not the start time it had
        self.orphan(A, {"id": A, "owner_ts": 111, "repo": "wallet"})
        self.dispatch()
        self.assertIsNone(p.poll())
        self.assertNotIn("leftover worker", self.outcome("done", A))
        self.assertFalse(any(e["event"] == "orphan-worker-killed" for e in self.worker_log()))
        self.assertFalse(os.path.exists(os.path.join(self.state, "runs", A + ".run.json")))

    def test_a_part_marked_running_without_a_task_is_failed(self):
        os.makedirs(os.path.join(self.state, "backlogs"), exist_ok=True)
        with open(os.path.join(self.state, "backlogs", BID + ".json"), "w") as fh:
            json.dump({"id": BID, "approved_msg": 5, "state": "active", "expires_at": "2099-01-01T00:00:00Z",
                       "approval": {"approval_ts": 6, "kind": "reaction", "how": THUMBS, "owner": OWNER,
                                    "source": "ledger"}, "text": "x",
                       "parts": [{"n": 1, "repo": "wallet", "text": "x", "state": "running", "task": B},
                                 {"n": 2, "repo": "wallet", "text": "y", "state": "pending", "stack": True}]}, fh)
        out = self.dispatch()                                 # no tasks/running/B.json: it died starting it
        self.assertIn(f"{BID} part 1: marked failed", out)
        with open(os.path.join(self.state, "backlogs", BID + ".json")) as fh:
            b = json.load(fh)
        self.assertEqual([p["state"] for p in b["parts"]], ["failed", "skipped"])
        self.assertFalse(b["parts"][0]["pushed"])
        self.assertTrue(any(e["event"] == "recovered-orphan-part" and e["id"] == B for e in self.worker_log()))
        self.assertEqual(self.started(), [])

    def test_no_orphans_no_change(self):
        self.dispatch()
        self.assertEqual(self.tasks("done"), [])
        self.assertEqual(self.tasks("running"), [])
        self.assertFalse(any(e["event"] == "recovered-orphan" for e in self.worker_log()))


if __name__ == "__main__":
    import unittest
    unittest.main()
