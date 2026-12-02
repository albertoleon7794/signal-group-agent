"""Order options for PR actions (2026-11-28): --reopen (the dispatcher reopens a closed, unmerged worker/ PR on
the host before the run) and --review-prs (comment-only reviews on the named PRs, passed to the hook as
SW_TASK_REVIEW_PRS). Both only when the approved text asks for them."""
import json, os

from test_worker_stage_a import PR_BRANCH, TID
from test_worker_tracks import Rig

AFTER = ("pr view 7 --repo acme/wallet --json state,headRefName", {"state": "OPEN", "headRefName": PR_BRANCH}, 0)


class Reopen(Rig):
    def test_reopen_a_closed_pr_when_the_order_says_so(self):
        self.github(pr=self.pr(state="CLOSED"), extra=[AFTER, ("pr reopen 7", "", 0)])
        msg = self.approve("Work order: in wallet, reopen PR 7 and finish the fixes. --reopen")
        self.queue({"id": TID, "approved_msg": msg, "repo": "wallet", "pr": 7, "reopen": True})
        self.dispatch()
        self.assertIn("- status: done", self.outcome("done", TID))
        calls = [c["args"] for c in self.gh_calls()]
        self.assertIn(["pr", "reopen", "7", "--repo", "acme/wallet"], calls)

    def test_closed_pr_without_reopen_and_text_without_the_option(self):
        self.github(pr=self.pr(state="CLOSED"), extra=[AFTER, ("pr reopen 7", "", 0)])
        self.run_task(pr=7)
        self.assertIn("needs --reopen", self.outcome("rejected", TID))
        msg = self.approve("Work order: in wallet, reopen PR 7 please.")
        tid = "T20261126120000-abc779"
        self.queue({"id": tid, "approved_msg": msg, "repo": "wallet", "pr": 7, "reopen": True})
        self.dispatch()
        self.assertIn("a work order must carry `--reopen`", self.outcome("rejected", tid))
        self.assertFalse([c for c in self.gh_calls() if c["args"][:2] == ["pr", "reopen"]])

    def test_merged_pr_or_failed_reopen_is_refused(self):
        self.github(pr=self.pr(state="MERGED"), extra=[AFTER, ("pr reopen 7", "", 0)])
        msg = self.approve("Work order: in wallet, PR 7. --reopen")
        self.queue({"id": TID, "approved_msg": msg, "repo": "wallet", "pr": 7, "reopen": True})
        self.dispatch()
        self.assertIn("is merged", self.outcome("rejected", TID))
        self.github(pr=self.pr(state="CLOSED"), extra=[
            ("pr view 7 --repo acme/wallet --json state,headRefName", {"state": "CLOSED", "headRefName": PR_BRANCH}, 0),
            ("pr reopen 7", "cannot reopen", 1)])
        msg = self.approve("Work order: in wallet, PR 7 again. --reopen")
        tid = "T20261126120000-abc780"
        self.queue({"id": tid, "approved_msg": msg, "repo": "wallet", "pr": 7, "reopen": True})
        self.dispatch()
        self.assertIn("could not be reopened", self.outcome("rejected", tid) + self.outcome_any(tid))

    def outcome_any(self, tid):
        for st in ("done", "rejected"):
            try:
                return self.outcome(st, tid)
            except (OSError, AssertionError):
                pass
        return ""

    def test_task_py(self):
        r = self.task_py("submit", "--owner-ts", str(self.ts), "--repo", "wallet", "--reopen")
        self.assertIn("give --pr <N>", r.stderr)
        r = self.task_py("submit", "--owner-ts", str(self.ts), "--repo", "wallet", "--pr", "7", "--reopen",
                         "--review-prs", "1130,#1131")
        self.assertEqual(r.returncode, 0, r.stderr)
        [n] = self.tasks("queue")
        with open(os.path.join(self.data, "tasks", "queue", n)) as fh:
            t = json.load(fh)
        self.assertEqual((t["reopen"], t["review_prs"]), (True, [1130, 1131]))
        r = self.task_py("submit", "--owner-ts", str(self.ts), "--repo", "wallet", "--review-prs", "x")
        self.assertIn("--review-prs takes pull request numbers", r.stderr)


class ReviewPRs(Rig):
    def test_named_prs_reach_the_hook_and_prompt(self):
        self.github()
        msg = self.approve("Work order: in wallet, review the partner team's PR 1130 and post the verdict. --review-prs 1130")
        self.queue({"id": TID, "approved_msg": msg, "repo": "wallet", "review_prs": [1130]})
        self.dispatch()
        self.assertIn("- status: done", self.outcome("done", TID))
        hook = self.hook_of(TID)
        self.assertIn("SW_TASK_REVIEW_PRS=1130", hook)
        self.assertIn("SW_TASK_STARTED=20", hook)
        p = self.prompt()
        self.assertIn("gh pr review <N> --comment", p)
        self.assertIn("Never --approve", p)

    def test_text_must_name_exactly_these_prs(self):
        self.github()
        msg = self.approve("Work order: in wallet, review PR 1130. --review-prs 1130")
        self.queue({"id": TID, "approved_msg": msg, "repo": "wallet", "review_prs": [1130, 1131]})
        self.dispatch()
        self.assertIn("does not name exactly these PRs", self.outcome("rejected", TID))
        tid = "T20261126120000-abc781"
        self.queue(self.task(self.ts, tid=tid, review_prs=[1130]))   # the owner's own text says nothing of it
        self.dispatch()
        self.assertIn("--review-prs 1130", self.outcome("rejected", tid))

    def test_bad_values_are_rejected(self):
        self.github()
        for v in ([], [0], [1, 1], list(range(1, 8)), "1130"):
            with self.subTest(v=v):
                tid = "T20261126120000-abc7" + str(len(str(v))).zfill(2)
                self.queue(self.task(self.ts, tid=tid, review_prs=v))
                self.dispatch()
                self.assertIn("review_prs is a list", self.outcome("rejected", tid))
