"""The sign-off check before a host-side merge or enqueue (A-signoff-16): merge_step() runs the same
inspection as before a model pass on base..head right before gh pr merge or enqueuePullRequest. A pass
merges as before; a failure is repaired (the head moves, the merge waits and is pinned to the new head) or
the merge is refused. signoff_inspect and signoff_fix are stubbed here (the git side is covered in
test_worker_signoff_check); GitHub is faked in process as in test_worker_merge."""
import os, unittest

from test_worker_merge import Host, view, SHA, SHA2

BAD = {"own_ok": [], "own_bad": [("c" * 40, "no Signed-off-by: for the worker")], "skipped": [], "foreign": []}
OK = {"own_ok": [("c" * 40, "ok")], "own_bad": [], "skipped": [], "foreign": []}


class SignoffStubs(Host):
    def setUp(self):
        super().setUp()
        os.environ["SW_SIGNOFF_CHECK"] = "1"
        self.addCleanup(os.environ.__setitem__, "SW_SIGNOFF_CHECK", "0")
        d = self.d
        self.bad, self.fixes, self.inspected, self.refuse = {SHA}, [], [], None

        def inspect(path, token, up, pr):
            head = self.last_view.get(pr, {}).get("headRefOid", SHA)
            self.inspected.append((pr, head))
            return {"res": BAD if head in self.bad else OK, "head": head, "pr": pr}
        d.signoff_inspect = inspect

        def fix(repo, ctx, me, where):
            self.fixes.append((ctx["head"], me, where))
            if self.refuse:
                raise d.SignoffRefused(self.refuse)
            return SHA2
        d.signoff_fix = fix

    def enqueue_calls(self):
        return [a for a in self.merges if a[:2] == ["api", "graphql"] and "enqueuePullRequest" in a[3]]


class SignoffBeforeMerge(SignoffStubs):
    def test_clean_pr_merges_as_before(self):
        self.bad = set()
        self.views = {7: [view(7)]}
        bid = self.train([7])
        self.step()
        [call] = self.merge_calls()
        self.assertEqual(call[-1], SHA)
        self.assertEqual(self.inspected, [(7, SHA)])
        self.assertEqual(self.fixes, [])
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merged")

    def test_merge_waits_after_a_repair_then_merges_the_new_head(self):
        self.views = {7: [view(7), view(7, headRefOid=SHA2)]}
        bid = self.train([7])
        self.step()
        self.assertEqual(self.merge_calls(), [])                  # never merged at the failing head
        self.assertEqual(len(self.fixes), 1)
        self.assertEqual(self.fixes[0][:2], (SHA, "workeracct"))
        self.assertIn("before the host-side merge of " + bid, self.fixes[0][2])
        p = self.rec(bid)["parts"][0]
        self.assertEqual((p["state"], p["phase"]), ("merging", "checks"))
        self.assertIn("SIGNOFF REPAIRED", p["waiting"])
        self.step()
        [call] = self.merge_calls()
        self.assertEqual(call[-1], SHA2)                          # pinned to the repaired head
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merged")

    def test_merge_refused_when_the_repair_is_refused_and_the_train_stops(self):
        self.refuse = "the PR was opened by alice, not the worker's account (workeracct): not ours to rewrite"
        self.views = {7: [view(7)], 8: [view(8)]}
        bid = self.train([7, 8])
        self.step(3)
        self.assertEqual(self.merge_calls(), [])
        parts = self.rec(bid)["parts"]
        self.assertEqual(parts[0]["state"], "refused")
        self.assertIn("SIGNOFF REFUSED", parts[0]["reason"])
        self.assertIn("not ours to rewrite", parts[0]["reason"])
        self.assertEqual(parts[1]["state"], "skipped")
        self.assertTrue(any(e.startswith("MERGE REFUSED: wallet PR #7") and "SIGNOFF REFUSED" in e
                            for e in self.events("merge")))

    def test_enqueue_waits_after_a_repair_then_enqueues_the_new_head(self):
        self.queue_on = True
        self.views = {7: [view(7, mergeStateStatus="BLOCKED"), view(7, headRefOid=SHA2, mergeStateStatus="BLOCKED")]}
        bid = self.train([7])
        self.step()
        self.assertEqual(self.enqueue_calls(), [])
        self.assertIn("before the host-side enqueue of " + bid, self.fixes[0][2])
        self.step()
        [call] = self.enqueue_calls()
        self.assertIn("sha=" + SHA2, call)
        self.assertEqual(self.rec(bid)["parts"][0]["enqueued"], SHA2)
        self.assertEqual(self.merge_calls(), [])

    def test_enqueue_refused_when_the_repair_is_refused(self):
        self.queue_on = True
        self.refuse = "the tree would change"
        self.views = {7: [view(7, mergeStateStatus="BLOCKED")]}
        bid = self.train([7])
        self.step()
        self.assertEqual(self.enqueue_calls(), [])
        p = self.rec(bid)["parts"][0]
        self.assertEqual(p["state"], "refused")
        self.assertIn("SIGNOFF REFUSED", p["reason"])

    def test_clean_pr_enqueues_as_before(self):
        self.bad = set()
        self.queue_on = True
        self.views = {7: [view(7, mergeStateStatus="BLOCKED")]}
        bid = self.train([7])
        self.step()
        [call] = self.enqueue_calls()
        self.assertIn("sha=" + SHA, call)
        self.assertEqual(self.fixes, [])
        self.assertEqual(self.rec(bid)["parts"][0]["phase"], "queued")

    def test_unreadable_check_waits_then_is_refused(self):
        def inspect(path, token, up, pr):
            raise self.d.Reject("fetch failed")
        self.d.signoff_inspect = inspect
        self.views = {7: [view(7)]}
        bid = self.train([7])
        self.step()
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merging")
        self.t += self.d.MERGE_WAIT + 1
        self.step()
        p = self.rec(bid)["parts"][0]
        self.assertEqual(p["state"], "refused")
        self.assertIn("sign-off check could not read", p["reason"])
        self.assertEqual(self.merge_calls(), [])

    def test_off_switch_skips_the_check(self):
        os.environ["SW_SIGNOFF_CHECK"] = "0"
        self.views = {7: [view(7)]}
        self.train([7])
        self.step()
        self.assertEqual((self.inspected, len(self.merge_calls())), ([], 1))


class AutoEnqueueSignoff(SignoffStubs):
    """The standing auto-enqueue goes through merge_step too: the same check before its enqueue."""
    BID = "B20261128120000-abcdef"

    def setUp(self):
        super().setUp()
        import merging
        self.seg = merging.new_segment(self.t - 3600, max_actions=3)
        self.seg["prs"] = [7]
        self.d.save_backlog({"id": self.BID, "approved_msg": 123, "state": "active", "registered_at": "x",
                             "approval": self.approval(), "expires_at": self.seg["expires_at"], "text": "plan",
                             "parts": [{"n": 1, "repo": "wallet", "pr": 7, "text": "x", "state": "done"}],
                             "segment": self.seg})
        self.queue_on = True
        self.w["auto_enqueue"] = True

    def tick(self):
        self.t += self.d.AUTO_ENQUEUE_EVERY + 1
        return self.d.auto_enqueue_tick(self.w, now=self.t)

    def test_auto_enqueue_refused(self):
        self.refuse = "another author's commit is in the range"
        self.views = {7: [view(7, mergeStateStatus="BLOCKED")]}
        self.assertEqual(self.tick(), 1)
        self.step()
        self.assertEqual(self.enqueue_calls(), [])
        self.assertTrue(any("SIGNOFF REFUSED" in e for e in self.events("merge")))

    def test_auto_enqueue_repaired_then_enqueued(self):
        blocked = view(7, mergeStateStatus="BLOCKED")             # read by the tick, then by the first step
        self.views = {7: [blocked, blocked, view(7, headRefOid=SHA2, mergeStateStatus="BLOCKED")]}
        self.assertEqual(self.tick(), 1)
        self.step()
        self.assertEqual(self.enqueue_calls(), [])
        self.assertEqual(len(self.fixes), 1)
        self.step()
        [call] = self.enqueue_calls()
        self.assertIn("sha=" + SHA2, call)


if __name__ == "__main__":
    unittest.main()
