"""No no-op review passes: a NOT CLEARED review whose only reasons are waiting ones ("waits on #12",
"checks not reported yet", "CI pending") queues no review pass (logged review-pass-skipped-waiting);
any other reason, or a reason the rule does not recognise, still queues one. The cancel side (the agent
dropping a queued automatic pass by its id, the grant kept) is in test_worker_cancel."""
import os, sys, time

from common import REPO
from test_worker_upkeep import HEAD, Poll, review

sys.path.insert(0, os.path.join(REPO, "worker"))
import prwork  # noqa: E402

OLD = "2020-01-01T00:00:00Z"


class WaitingOnlyRule(Poll):
    WAITING = ["NOT CLEARED: waits on #12", "NOT CLEARED at abcdef1\n- waits on #12 to merge\n- checks not reported yet",
               "**NOT CLEARED** — CI pending", "NOT CLEARED\n\nCI is still running; waiting on PR #3.",
               "NOT CLEARED: checks have not run yet", "not cleared: depends on #4 and #5 merging",
               "NOT CLEARED: blocked on #9"]
    OTHER = ["NOT CLEARED: waits on #12; the test is wrong", "NOT CLEARED", "Please fix the typo",
             "NOT CLEARED: fails on #12", "NOT CLEARED: required checks failing",
             "NOT CLEARED: CI pending\n\nAlso rename foo to bar.", "CI pending", f"CLEARED at {HEAD}"]

    def test_rule(self):
        for b in self.WAITING:
            with self.subTest(body=b):
                self.assertTrue(prwork.waiting_only(b))
        for b in self.OTHER:
            with self.subTest(body=b):
                self.assertFalse(prwork.waiting_only(b))

    def test_waiting_only_review_queues_no_pass(self):
        self.grant()
        self.poll(self.pr(reviews={"nodes": [review("alice", "NOT CLEARED: waits on #12; checks not reported yet",
                                                    state="COMMENTED", at=OLD)]}), now=time.time() + 10_000)
        self.assertEqual(self.queued(), [])
        log = self.worker_log()
        self.assertTrue(any(e.get("event") == "review-pass-skipped-waiting" and e.get("pr") == 7 for e in log), log)
        self.assertFalse(any(e.get("event") == "review-pass-auto-queued" for e in log))
        self.assertEqual(self.left(), 3)                           # no upkeep action used
        # Seen: the same review does not come back on the next poll; a real comment later does queue.
        self.poll(self.pr(reviews={"nodes": [
            review("alice", "NOT CLEARED: waits on #12; checks not reported yet", state="COMMENTED", at=OLD),
            review("bob", "NOT CLEARED: the error path leaks the key", state="COMMENTED", rid=2, at=OLD)]}),
            now=time.time() + 20_000)
        [q] = self.queued()
        self.assertTrue(q["review_pass"])

    def test_any_other_reason_still_queues(self):
        self.grant()
        self.poll(self.pr(reviews={"nodes": [review("alice", "NOT CLEARED: CI pending; also rename foo",
                                                    state="COMMENTED", at=OLD)]}), now=time.time() + 10_000)
        [q] = self.queued()
        self.assertEqual((q["pr"], q["review_pass"]), (7, True))
        self.assertTrue(any(e.get("event") == "review-pass-auto-queued" for e in self.worker_log()))


if __name__ == "__main__":
    import unittest
    unittest.main()
