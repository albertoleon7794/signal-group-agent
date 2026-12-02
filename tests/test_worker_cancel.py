"""task.py cancel: stop a queued, held or running worker job. A queued task leaves the queue; a running
one gets SIGTERM to its process group, then SIGKILL after the grace period. Either ends "cancelled"
with a result file. The worktree and branch are kept, the reservation is released, the PR's standing
approval is revoked, the approval is not refunded, and a cancelled backlog part stops the parts
stacked on it while independent ones carry on."""
import json, os, re, subprocess, sys, time

from common import OWNER, direct_msg, reaction_msg
from test_approved_msg import THUMBS
from test_backlog import backlog_text
from test_worker_review_pass import PRWork, TID2
from test_worker_stage_a import PR_BRANCH, TID
from worker_common import DISPATCH, WorkerHome

A, B = "T20261127010101-aaaaaa", "T20261127010102-fedcba"
GRACE = 2


class Harness:
    """Shared by the plain and the GitHub-backed fixtures."""

    def cancel_env(self):
        self.env["SW_CANCEL_GRACE_SECONDS"] = str(GRACE)

    def task_py(self, *args):
        return subprocess.run([sys.executable, "-B", self.path("task.py"), *args], env=self.env, capture_output=True,
                              text=True, timeout=90)

    def flag(self, *names):
        for n in names:
            with open(os.path.join(self.claude_log, n), "w"):
                pass

    def runs(self):
        p = os.path.join(self.claude_log, "runs")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [l.split() for l in fh if l.strip()]

    def started(self):
        return [r[1] for r in self.runs() if r[0] == "start"]

    def wait_for(self, cond, timeout=60):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.1)
        return False

    def start_dispatch(self):
        p = subprocess.Popen([sys.executable, "-B", DISPATCH, "--once"], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return p

    def finish(self, p):
        self.flag("release")
        out, err = p.communicate(timeout=120)
        self.assertEqual(p.returncode, 0, out + err)
        return out

    def reservations(self):
        p = os.path.join(self.home, ".signal-worker-cache", "wk-heavy", "reservations.json")
        if not os.path.exists(p):
            return {}
        with open(p) as fh:
            return json.load(fh)

    def ledger(self):
        p = os.path.join(self.state, "ledger.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def alive(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        try:                                              # a zombie is not alive
            with open(f"/proc/{pid}/stat") as fh:
                return fh.read().split(")")[-1].split()[0] != "Z"
        except OSError:
            return True

    def worker_pid(self):
        with open(os.path.join(self.claude_log, "pid")) as fh:
            return int(fh.read().strip())

    def request_id(self, out):
        m = re.search(r"cancel request (C[0-9]{14}-[0-9a-f]{6})", out)
        self.assertTrue(m, out)
        return m.group(1)


class Queued(Harness, WorkerHome):
    def setUp(self):
        super().setUp()
        self.cancel_env()
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="fix the docs", ts=self.ts),
                            direct_msg(OWNER, text="fix the tests", ts=self.ts + 1))
        self.render()

    def test_cancel_a_queued_task(self):
        self.queue(self.task(self.ts, tid=A))
        r = self.task_py("cancel", A, "--reason", "wrong repo", "--wait", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"for task {A} (queue)", r.stdout)
        self.assertIn("no answer yet", r.stdout)
        rid = self.request_id(r.stdout)
        self.dispatch()
        self.assertIsNone(self.prompt())                      # no worker ran
        self.assertEqual(self.tasks("queue"), [])
        md = self.outcome("done", A)
        self.assertIn("- status: cancelled", md)
        self.assertIn("- reason: cancelled by owner: wrong repo", md)
        self.assertIn("- approval: used", md)
        self.assertIn("never started", md)
        r = self.task_py("cancel", "--request", rid)
        self.assertIn(f"{A}: cancelled: it was queued", r.stdout)
        # list and status show the state.
        self.assertIn(f"{A}  [cancelled]", self.task_py("list").stdout)
        self.assertIn(f"{A}: done (cancelled)", self.task_py("status", A).stdout)
        # No refund: the same message is never dispatched again, by task.py or the dispatcher.
        self.assertTrue(any(e.get("id") == A and e.get("owner_ts") == self.ts for e in self.ledger()))
        r = self.task_py("submit", "--owner-ts", str(self.ts), "--repo", "wallet")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(f"already task {A}", r.stderr)
        self.queue(self.task(self.ts, tid=B))
        self.dispatch()
        self.assertIn("already dispatched", self.outcome("rejected", B))
        self.assertIsNone(self.prompt())

    def test_unknown_finished_and_bad_ids(self):
        r = self.task_py("cancel", "T20261127999999-ffffff")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no task T20261127999999-ffffff", r.stderr)
        r = self.task_py("cancel", "nonsense")
        self.assertEqual(r.returncode, 2)
        self.assertIn("is not a task id", r.stderr)
        r = self.task_py("cancel")
        self.assertIn("give exactly one of", r.stderr)
        r = self.task_py("cancel", A, "--all")
        self.assertIn("give exactly one of", r.stderr)
        self.queue(self.task(self.ts, tid=A))
        self.dispatch()                                       # runs and finishes
        r = self.task_py("cancel", A)
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"task {A} has already finished (done)", r.stderr)
        r = self.task_py("cancel", "--wo", "WO-9")
        self.assertEqual(r.returncode, 1)
        self.assertIn("WO-9 is not a work order", r.stderr)
        # The dispatcher says so too, for a request that reaches it.
        d = os.path.join(self.data, "tasks", "cancel")
        os.makedirs(d)
        for rid, tid in (("C20261127000001-aaaaaa", A), ("C20261127000002-fedcba", "T20261127999999-ffffff")):
            with open(os.path.join(d, rid + ".json"), "w") as fh:
                json.dump({"task": tid, "reason": ""}, fh)
        with open(os.path.join(d, "C20261127000003-cccccc.json"), "w") as fh:
            json.dump({"bogus": True}, fh)
        self.dispatch()
        out = os.path.join(self.data, "tasks", "cancel-results")
        with open(os.path.join(out, "C20261127000001-aaaaaa.txt")) as fh:
            self.assertIn("already finished (done)", fh.read())
        with open(os.path.join(out, "C20261127000002-fedcba.txt")) as fh:
            self.assertIn("no such task", fh.read())
        with open(os.path.join(out, "C20261127000003-cccccc.txt")) as fh:
            self.assertIn("refused", fh.read())
        self.assertIn("- status: done", self.outcome("done", A))

    def test_cancel_by_work_order(self):
        msg = self.now() - 60_000
        with open(self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": msg, "recipients": [OWNER], "group": None, "wo": 3, "edit_of": None,
                                 "message": "WO-3\nWork order: in wallet, fix the docs."}) + "\n")
        self.write_messages(reaction_msg(OWNER, THUMBS, msg, ts=msg + 1000))
        self.queue({"id": A, "approved_msg": msg, "repo": "wallet"})
        self.queue(self.task(self.ts, tid=B))                 # another job: untouched
        r = self.task_py("cancel", "--wo", "WO-3", "--wait", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"WO-3: {A}", r.stdout)
        self.dispatch()
        self.assertIn("- status: cancelled", self.outcome("done", A))
        self.assertIn(f"- approved_msg: {msg}", self.outcome("done", A))
        self.assertIn("- status: done", self.outcome("done", B))
        self.assertTrue(any(e.get("id") == A and e.get("approved_msg") == msg for e in self.ledger()))


class Running(Harness, WorkerHome):
    def setUp(self):
        super().setUp()
        self.cancel_env()
        self.ts = self.now()
        self.write_messages(direct_msg(OWNER, text="fix the docs", ts=self.ts),
                            direct_msg(OWNER, text="fix the tests", ts=self.ts + 1))
        self.render()

    def test_cancel_a_running_task_that_ignores_sigterm(self):
        self.flag("hold", "ignoreterm")
        self.queue(self.task(self.ts, tid=A))
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: self.started() == [A]), self.runs())
        self.assertIn(f"wkworker-{A}", self.reservations())
        pid = self.worker_pid()
        wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", A)
        self.assertTrue(os.path.isdir(wt))
        self.assertIn(f"{A}  [running]", self.task_py("list").stdout)
        t0 = time.monotonic()
        r = self.task_py("cancel", A, "--reason", "not needed")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"{A}: running: stopping it now", r.stdout)
        self.assertIn(f"SIGKILL after {GRACE} s", r.stdout)
        out, err = p.communicate(timeout=120)              # no release: only the cancel ends the run
        self.assertEqual(p.returncode, 0, out + err)
        took = time.monotonic() - t0
        # SIGTERM reached it and was ignored; SIGKILL followed after the grace period.
        with open(os.path.join(self.claude_log, "signals")) as fh:
            self.assertIn("term", fh.read())
        self.assertFalse(self.alive(pid))
        self.assertNotIn("end", [r[0] for r in self.runs()])
        self.assertGreaterEqual(took, GRACE)
        self.assertLess(took, 25)                             # well before the fake's own 30 s hold
        md = self.outcome("done", A)
        self.assertIn("- status: cancelled", md)
        self.assertIn("- reason: cancelled by owner: not needed", md)
        self.assertIn("- approval: used", md)
        self.assertIn("SIGKILL after", md)
        # The reservation is released, and the worktree and its branch are kept (never deleted or reset).
        self.assertEqual(self.reservations(), {})
        self.assertTrue(os.path.isdir(wt))
        branch = self.git("-C", self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/worker/")
        self.assertTrue(branch.startswith(f"worker/{A}"), branch)
        self.assertIn(f"- worktree: kept {wt}", md)
        self.assertEqual(self.tasks("running"), [])
        self.assertTrue(any(e.get("launched") == A for e in self.ledger()))
        # No refund: the same message is refused again.
        self.queue(self.task(self.ts, tid=B))
        self.dispatch()
        self.assertIn("already dispatched", self.outcome("rejected", B))

    def test_cancel_all(self):
        self.set_worker(max_parallel=1)
        self.render()
        self.flag("hold")
        self.queue(self.task(self.ts, tid=A))
        self.queue(self.task(self.ts + 1, tid=B))
        bid = "B20261127010101-abcdef"
        os.makedirs(os.path.join(self.state, "backlogs"), exist_ok=True)
        with open(os.path.join(self.state, "backlogs", bid + ".json"), "w") as fh:
            json.dump({"id": bid, "approved_msg": 5, "state": "active", "expires_at": "2099-01-01T00:00:00Z",
                       "approval": {"approval_ts": 6, "kind": "reaction", "how": THUMBS, "owner": OWNER,
                                    "source": "ledger"}, "text": "x",
                       "parts": [{"n": 1, "repo": "wallet", "text": "x", "state": "pending"}]}, fh)
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: self.started() == [A]), self.runs())
        r = self.task_py("cancel", "--all", "--reason", "stop everything")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"{A}: running: stopping it now", r.stdout)
        self.assertIn(f"{B}: cancelled: it was queued", r.stdout)
        self.assertIn(f"{bid}: backlog cancelled: 1 part(s)", r.stdout)
        out, err = p.communicate(timeout=120)
        self.assertEqual(p.returncode, 0, out + err)
        self.assertEqual(self.started(), [A])
        for t in (A, B):
            self.assertIn("- reason: cancelled by owner: stop everything", self.outcome("done", t))
        with open(os.path.join(self.state, "backlogs", bid + ".json")) as fh:
            b = json.load(fh)
        self.assertEqual((b["state"], b["parts"][0]["state"]), ("cancelled", "cancelled"))
        self.assertEqual(self.tasks("queue"), [])
        self.assertEqual(self.reservations(), {})
        r = self.task_py("cancel", "--all", "--wait", "1")
        self.assertIn("no answer yet", r.stdout)              # no dispatcher runs now; the request waits


class Backlog(Harness, WorkerHome):
    def setUp(self):
        super().setUp()
        self.cancel_env()
        self.render()

    def backlog(self, text):
        msg = self.now() - 60_000
        with open(self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": msg, "recipients": [OWNER], "group": None, "message": text,
                                 "edit_of": None}) + "\n")
        self.write_messages(reaction_msg(OWNER, THUMBS, msg, ts=msg + 1000))
        d = os.path.join(self.data, "tasks", "backlog-requests")
        os.makedirs(d)
        bid = "B20261127010101-abcdef"
        with open(os.path.join(d, bid + ".json"), "w") as fh:
            json.dump({"id": bid, "approved_msg": msg}, fh)
        return bid

    def backlog_state(self, bid):
        with open(os.path.join(self.state, "backlogs", bid + ".json")) as fh:
            return json.load(fh)

    def test_cancelled_track_stops_its_stacked_part_and_the_independent_one_runs(self):
        bid = self.backlog("Work order (backlog):\nPart 1: wallet --track A\nFirst.\nPart 2: wallet --track A\n"
                           "Second.\nPart 3: wallet --stack-on-previous\nThird, on the track.\nPart 4: wallet\n"
                           "Fourth, on its own.")
        self.flag("hold")
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: len(self.started()) == 2), self.runs())
        b = self.backlog_state(bid)
        track = b["parts"][0]["task"]
        self.assertEqual([x["state"] for x in b["parts"]], ["running", "running", "pending", "running"])
        r = self.task_py("cancel", track, "--reason", "track not wanted")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.wait_for(lambda: os.path.exists(os.path.join(self.data, "tasks", "done", track + ".md"))))
        self.finish(p)
        b = self.backlog_state(bid)
        self.assertEqual([x["state"] for x in b["parts"]], ["cancelled", "cancelled", "skipped", "done"])
        self.assertIn("did not finish and push (cancelled)", b["parts"][2]["reason"])
        self.assertEqual(b["state"], "finished")
        self.assertIn("- status: cancelled", self.outcome("done", track))
        self.assertEqual(len(self.started()), 2)              # the stacked part never ran


class RunningOnAPR(Harness, PRWork):
    def setUp(self):
        super().setUp()
        self.cancel_env()

    def grant(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "worker"))
        import prwork
        g = {}
        prwork.make_grant(g, "wallet", "acme/wallet", 7, PR_BRANCH, TID, 1)
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "grants.json"), "w") as fh:
            json.dump(g, fh)

    def test_cancel_revokes_the_prs_grant_and_reports_what_was_pushed(self):
        self.github_full()
        self.grant()
        self.flag("hold", "ignoreterm")
        self.queue({"id": TID, "approved_msg": self.approve(), "repo": "wallet", "pr": 7})
        p = self.start_dispatch()
        self.assertTrue(self.wait_for(lambda: self.started() == [TID]), self.runs())
        r = self.task_py("cancel", TID)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PR #7's standing approval revoked (wallet#7)", r.stdout)
        out, err = p.communicate(timeout=120)
        self.assertEqual(p.returncode, 0, out + err)
        md = self.outcome("done", TID)
        self.assertIn("- status: cancelled", md)
        self.assertIn("- reason: cancelled by owner: no reason given", md)
        self.assertIn(f"- pushed: {PR_BRANCH} at {self.pr_head[:12]} on the remote", md)
        self.assertIn("- pr: #7 (continued)", md)
        self.assertIn("- standing approval: revoked for PR #7 on cancel", md)
        self.assertNotIn("CI after the push", md)
        self.assertTrue(self.grants()["wallet#7"]["revoked"])
        self.assertTrue(os.path.isdir(self.wt))
        self.assertIn(f"- worktree: kept {self.wt}", md)
        # No later automatic work on that PR without a new 👍.
        os.remove(os.path.join(self.claude_log, "hold"))
        os.remove(os.path.join(self.claude_log, "ignoreterm"))
        self.queue_review()
        self.assertIn("was revoked", self.outcome("rejected", TID2))

    def test_cancel_a_queued_review_pass_by_id_keeps_the_grant(self):
        """The agent may drop a queued automatic pass (a no-op) by its id: the PR's standing approval stays."""
        self.github_full()
        self.grant()
        self.queue({"id": TID2, "repo": "wallet", "pr": 7, "review_pass": True})
        r = self.task_py("cancel", TID2, "--reason", "only waits on CI", "--wait", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.dispatch()
        md = self.outcome("done", TID2)
        self.assertIn("- status: cancelled", md)
        self.assertIn("- review_pass: PR #7", md)
        self.assertIn("- standing approval: kept for PR #7", md)
        self.assertIn("- approval: none used", md)
        self.assertFalse(self.grants()["wallet#7"].get("revoked"))
        self.assertEqual(self.tasks("queue"), [])
        self.assertIsNone(self.prompt())

    def test_cancel_all_with_a_queued_review_pass_revokes_the_grant(self):
        self.github_full()
        self.grant()
        self.queue({"id": TID2, "repo": "wallet", "pr": 7, "review_pass": True})
        r = self.task_py("cancel", "--all", "--wait", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.dispatch()
        md = self.outcome("done", TID2)
        self.assertIn("- standing approval: revoked for PR #7 on cancel", md)
        self.assertTrue(self.grants()["wallet#7"]["revoked"])
        self.assertIsNone(self.prompt())

    def test_cancel_a_held_task(self):
        self.github_full(extra=[("pr view 5 --repo acme/wallet --json state,mergedAt", {"state": "OPEN"}, 0)])
        self.queue(self.task(self.ts, tid=TID, after_prs=[5]))
        self.dispatch()
        self.assertEqual(self.tasks("queue"), [TID + ".json"])  # held for PR 5
        self.task_py("cancel", TID, "--wait", "0")
        self.dispatch()
        md = self.outcome("done", TID)
        self.assertIn("- status: cancelled", md)
        self.assertIn("held for --after-pr", md)
        self.assertEqual(self.tasks("queue"), [])


if __name__ == "__main__":
    import unittest
    unittest.main()
