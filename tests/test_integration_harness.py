"""Interactions between the merge/train/segment work, the housekeeping retry and cleanup, and the order
options of 2026-11-28 (the harness-autonomy integration): a train's tip merge and a multi-PR sequence's
parts get the one automatic retry inside their own record; "stop" drops it with the rest; cleanup leaves a
repo alone while a train or sequence there is live; --reopen and --review-prs never combine with --prs or
--merge; the agent's read-only git still files every such order. GitHub is faked in process; nothing reaches the network, the real state, config or work_dir."""
import json, os, subprocess, sys, unittest

from test_worker_merge import Host, TID, view
from test_session_fixture import GuardCase

NET = "API Error: Connection error."          # housekeep.classify: a network failure of the claude CLI
RETRY = {"enabled": True, "retry_delay_minutes": 0, "usage_resume_minutes": 60, "usage_resume_max_hours": 12}


class Base(Host):
    def setUp(self):
        super().setUp()
        self.w["retry"] = dict(RETRY)
        self.jobs = []

        def launch(job, w, active):
            self.jobs.append(job)
            active[job["tid"]] = {"repo": job["task"]["repo"], "pr": job["task"].get("pr"), "branch": "worker/x"}
            return self.d.STARTED
        self.d.launch = launch

    def tip_job(self, tid, bid, pr):
        task = {"id": tid, "repo": "wallet", "pr": pr, "merge_pass": True, "by": bid}
        return {"tid": tid, "task": task, "text": "", "approval": None}

    def retry(self, job, stderr=NET):
        return self.d.harness_retry(job, self.w, "failed", 1, "", stderr, [], "worker/x", self.repo, "u", None)


class TipMergeRetry(Base):
    def test_a_network_failure_of_a_tip_merge_is_retried_once_and_the_train_resumes(self):
        self.views = {7: [view(7, mergeStateStatus="BEHIND"), view(7, mergeStateStatus="BEHIND"), view(7)]}
        bid = self.train([7])
        self.step()
        tip = self.rec(bid)["parts"][0]["tip_task"]
        sec = self.retry(self.tip_job(tip, bid, 7))
        self.assertEqual(sec[0], "Automatic retry")
        self.assertIn(f"task.py backlog cancel {bid}", sec[1])
        self.finish(tip, "failed")
        self.step()
        p = self.rec(bid)["parts"][0]
        self.assertEqual((p["state"], p["phase"]), ("merging", "tip-merge"))   # not refused: retried
        self.assertNotEqual(p["tip_task"], tip)
        self.assertEqual((p["tip_merges"], p["tip_retried"]), (1, tip))        # outside the tip-merge cap
        with open(os.path.join(self.data, "tasks", "queue", p["tip_task"] + ".json")) as fh:
            self.assertEqual(json.load(fh)["by"], bid)
        # the retry is the only one: a second failure of the same kind stops the train
        sec2 = self.retry(self.tip_job(p["tip_task"], bid, 7))
        self.assertEqual(sec2[0], "No automatic retry")
        self.finish(p["tip_task"], "failed")
        self.step()
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "refused")
        self.assertEqual(self.merge_calls(), [])

    def test_a_tip_merge_retry_waits_for_its_time_and_succeeds(self):
        self.w["retry"]["retry_delay_minutes"] = 30
        self.views = {7: [view(7, mergeStateStatus="BEHIND"), view(7, headRefOid="c" * 40)]}
        bid = self.train([7])
        self.step()
        tip = self.rec(bid)["parts"][0]["tip_task"]
        self.retry(self.tip_job(tip, bid, 7))
        self.finish(tip, "failed")
        self.step()
        self.assertEqual(self.rec(bid)["parts"][0]["tip_task"], tip)            # not due yet
        self.t += 31 * 60
        self.step()
        p = self.rec(bid)["parts"][0]
        self.assertNotEqual(p["tip_task"], tip)
        self.finish(p["tip_task"])
        self.step()
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merged")

    def test_a_tip_merge_no_train_waits_on_is_not_retried(self):
        self.assertIsNone(self.retry(self.tip_job("T20261128120000-dddddd", "B20261128120000-eeeeee", 7)))

    def test_a_plain_merge_pass_is_still_not_retried(self):
        job = {"tid": "T20261128120000-dddddd", "task": {"id": "T20261128120000-dddddd", "repo": "wallet",
                                                         "pr": 7, "merge_pass": True}, "text": ""}
        self.assertIsNone(self.retry(job))


class SequenceRetry(Base):
    def test_a_sequence_part_is_retried_in_its_place_and_later_parts_wait(self):
        bid = self.train([7, 8], merge=False, text="Work order: fix the docs on #7 and #8")
        active = {}
        self.d.backlog_start({}, self.w, active)
        [j1] = self.jobs
        sec = self.retry(j1)
        self.assertEqual(sec[0], "Automatic retry")
        self.d.backlog_part_finished(j1, "failed", "worker/T7-x", False)
        p = self.rec(bid)["parts"][0]
        self.assertEqual((p["state"], p["retry"]["of"]), ("pending", j1["tid"]))
        self.assertNotIn("branch", p)                             # it continues its PR, never a branch too
        active.clear()
        self.d.backlog_start({}, self.w, active)                  # due now (delay 0): part 1 again, on PR #7
        self.assertEqual([j["task"]["pr"] for j in self.jobs], [7, 7])
        j2 = self.jobs[1]
        self.assertNotEqual(j2["tid"], j1["tid"])
        self.assertEqual(self.retry(j2)[0], "No automatic retry")  # once per part
        self.d.backlog_part_finished(j2, "failed", "worker/T7-x", False)
        active.clear()
        self.d.backlog_start({}, self.w, active)
        self.assertEqual(len(self.jobs), 2)                       # the sequence stops at part 1
        self.assertEqual(self.rec(bid)["parts"][1]["state"], "skipped")

    def test_a_retry_not_yet_due_holds_the_part_and_the_ones_after_it(self):
        self.w["retry"]["retry_delay_minutes"] = 30
        bid = self.train([7, 8], merge=False, text="Work order: fix the docs on #7 and #8")
        active = {}
        self.d.backlog_start({}, self.w, active)
        j1 = self.jobs[0]
        self.retry(j1)
        self.d.backlog_part_finished(j1, "failed", None, False)
        active.clear()
        self.d.backlog_start({}, self.w, active)
        self.assertEqual(len(self.jobs), 1)
        self.assertEqual([q["state"] for q in self.rec(bid)["parts"]], ["pending", "pending"])

    def test_a_plain_backlog_part_is_still_not_retried(self):
        job = {"tid": TID, "task": {"id": TID, "repo": "wallet"}, "backlog": ("B20261128120000-eeeeee", 0),
               "backlog_ctx": {}, "text": ""}
        self.assertIsNone(self.retry(job))


class Stop(Base):
    def test_cancel_drops_a_pending_retry_and_a_scheduled_one_tied_to_the_record(self):
        self.w["retry"]["retry_delay_minutes"] = 30
        bid = self.train([7, 8], merge=False, text="Work order: fix the docs on #7 and #8")
        active = {}
        self.d.backlog_start({}, self.w, active)
        j1 = self.jobs[0]
        self.retry(j1)
        self.d.backlog_part_finished(j1, "failed", None, False)
        rtid = "T20261128120500-ffffff"                           # a queued retry that names the record
        self.d.housekeep.queue_put(self.d.RETRY_QUEUE, rtid, {"tid": rtid, "of": TID, "kind": "network", "due": 0,
                                                              "job": {"task": {"id": rtid, "repo": "wallet",
                                                                               "backlog": bid}}})
        self.d.cancel_backlog(bid)
        self.assertEqual([q["state"] for q in self.rec(bid)["parts"]], ["cancelled", "cancelled"])
        self.assertEqual(os.listdir(self.d.RETRY_QUEUE), [])
        self.t += 3600
        active.clear()
        self.d.backlog_start({}, self.w, active)
        self.assertEqual(len(self.jobs), 1)

    def test_cancel_of_a_train_waiting_on_a_tip_retry_never_queues_it(self):
        self.views = {7: [view(7, mergeStateStatus="BEHIND")]}
        bid = self.train([7])
        self.step()
        tip = self.rec(bid)["parts"][0]["tip_task"]
        self.retry(self.tip_job(tip, bid, 7))
        self.finish(tip, "failed")
        self.d.cancel_backlog(bid)
        self.step(2)
        p = self.rec(bid)["parts"][0]
        self.assertEqual((p["state"], p["tip_task"]), ("cancelled", tip))
        q = os.path.join(self.data, "tasks", "queue")
        self.assertEqual([n for n in os.listdir(q) if n.endswith(".json") and n != tip + ".json"], [])


class CleanupAndTrains(Base):
    def test_cleanup_skips_a_repo_with_a_live_train_and_resumes_after_it(self):
        bid = self.train([7, 8])
        self.assertEqual(self.d.trains_busy(), {"wallet"})
        runs = []

        class Th:
            def __init__(self, target, args, name, daemon):
                runs.append(args[0])

            def start(self):
                pass

            def is_alive(self):
                return False
        self.d.threading = type("T", (), {"Thread": Th})
        self.d.CLEANUP_EVERY = 0
        self.w["cleanup_merged"] = True
        self.d.cleanup_tick(self.w, {})
        self.assertEqual(runs, [{}])                              # wallet left alone while the train is live
        self.d.cancel_backlog(bid)
        self.assertEqual(self.d.trains_busy(), set())
        self.d.cleanup_tick(self.w, {})
        self.assertEqual(runs[-1], {"wallet": self.repo})


class OrderOptions(unittest.TestCase):
    def test_parse_task_refuses_reopen_or_review_prs_with_prs_or_merge(self):
        from test_worker_parallel import load_dispatch
        d = load_dispatch()
        w = {"repos": {"wallet": "/nonexistent"}}
        base = {"id": TID, "repo": "wallet", "approved_msg": 1}
        for extra in ({"prs": [7, 8], "review_prs": [9]}, {"pr": 7, "merge": True, "reopen": True},
                      {"pr": 7, "merge": True, "review_prs": [9]}):
            with self.subTest(extra=extra), self.assertRaises(d.Reject):
                d.parse_task(json.dumps(dict(base, **extra)).encode(), TID, w)


class OrderOptionsTaskPy(Base):
    def test_task_py_refuses_the_same(self):
        ts = str(self.now())
        for args in (["--prs", "7,8", "--review-prs", "9"], ["--pr", "7", "--merge", "--reopen"],
                     ["--pr", "7", "--merge", "--review-prs", "9"]):
            r = subprocess.run([sys.executable, "-B", self.path("task.py"), "submit", "--owner-ts", ts, "--repo",
                                "wallet", *args], env=self.env, capture_output=True, text=True, timeout=60)
            with self.subTest(args=args):
                self.assertNotEqual(r.returncode, 0)
                self.assertRegex(r.stderr, r"--review-prs is for a single task|--merge is a merge order")
        self.assertEqual(self.tasks("queue"), [])


class ReadOnlySessionGit(GuardCase):
    """The agent's read-only git (SAS_GIT_READONLY) governs its own git commands only: the orders it files
    for host-side merges, trains, segment actions, stops and cleanup are task.py calls, never git."""
    def test_orders_for_host_side_merging_and_stopping_still_pass(self):
        self.env["SAS_GIT_READONLY"] = "1"
        self.env["SAS_GIT_SANDBOX"] = "0"
        bid = "B20261128120000-abcdef"
        for cmd in ("python3 scripts/task.py submit --approved-msg 1 --repo wallet --pr 7 --merge",
                    "python3 scripts/task.py submit --approved-msg 1 --repo wallet --prs 7,8 --merge",
                    f"python3 scripts/task.py submit --segment {bid} --repo wallet --pr 7 --tip-merge",
                    f"python3 scripts/task.py revoke-segment {bid}", f"python3 scripts/task.py backlog cancel {bid}",
                    "python3 scripts/task.py cancel --all", "git log --oneline -3"):
            with self.subTest(cmd=cmd):
                self.assertAllowed(cmd)
        self.assertDenied("git merge origin/main")                 # the session itself never merges


if __name__ == "__main__":
    unittest.main()
