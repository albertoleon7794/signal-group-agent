"""Hotfix 1130 regressions (2026-11-30, example-wallet PRs #1175 and #1183).

Bug 1: at 20:56:17Z and 20:56:22Z the upkeep queued restack passes for two PRs based directly on the
repo's worker.default_base (feat/example-base): it compared the base only with GitHub's default branch
(main), so a PR on feat/example-base looked "stacked", and feat/example-base moving looked like "a lower
PR in its stack" moving. Both had been stacked before (on worker/ branches GitHub auto-deleted after the lower
PRs merged, retargeting them to feat/example-base). One had a live CLEARED review at its head.

Bug 2: both passes started at 20:59:17Z and 20:59:27Z although cancel requests for them had been waiting
since 20:58:09Z and 20:58:39Z: cancels were read once per dispatcher pass, before minutes of start-up work.

GitHub is faked in process; nothing reaches the network."""
import json, os, sys, time, unittest

from worker_common import REPO, WorkerHome
import test_worker_upkeep as twu
import test_worker_upkeep_1130 as tu
from test_worker_merge import Host
from test_worker_housekeeping import load_dispatch

sys.path.insert(0, os.path.join(REPO, "worker"))
import cancelgate  # noqa: E402
import prwork  # noqa: E402
import restackgate  # noqa: E402

HEAD, LOWER_TIP, FEAT = twu.HEAD, "e" * 40, "feat/example-base"
OLD = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7200))


def logged(home, event):
    return [e for e in home.worker_log() if e["event"] == event] if os.path.exists(
        os.path.join(home.data, "worker.log")) else []


class UpkeepRestack(twu.Poll):
    """Bug 1 in the poll: worker.default_base is feat/example-base, GitHub's default branch is main."""
    wextra = {"default_base": {"wallet": FEAT}}

    def behind(self, base, by=3):
        self.answers[f"api repos/o/wallet/compare/{base}...{HEAD}"] = (0, {
            "status": "diverged", "behind_by": by, "base_commit": {"sha": "d" * 40, "commit": {"committer": {
                "date": OLD}}}})

    def test_2056_pr_on_the_worker_default_base_is_never_restacked(self):
        """The 20:56 scenario: once stacked on worker/lower; the lower PR merged, GitHub deleted worker/lower and
        retargeted the PR to feat/example-base; feat then moved on. A CLEARED review names the head."""
        self.grant()
        self.answers["pr list --repo o/wallet --head worker/lower --state open"] = (0, [{"number": 5}])
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [])
        self.behind("worker/lower", by=0)
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False))        # stacked: up to date, nothing to do
        self.assertEqual(self.queued(), [])
        # The lower PR merged; its branch is gone (auto-delete), so only its PR record is found, by name.
        self.answers["pr list --repo o/wallet --head worker/lower --state open"] = (0, [])
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [
            {"number": 5, "headRefName": "worker/lower", "baseRefName": FEAT, "headRefOid": LOWER_TIP}])
        self.answers[f"api repos/o/wallet/compare/{LOWER_TIP}...{HEAD}"] = (0, {"status": "ahead", "ahead_by": 1})
        self.behind(FEAT)
        cleared = {"nodes": [twu.review("alice", f"CLEARED at {HEAD}")]}
        for _ in range(3):
            self.poll(self.pr(baseRefName=FEAT, isDraft=False, reviews=cleared))
        self.assertEqual(self.queued(), [])
        self.assertEqual(logged(self, "upkeep-restack-queued"), [])
        self.assertEqual(self.gh("api", f"repos/o/wallet/compare/{FEAT}...{HEAD}"), [])   # never even compared
        skipped = logged(self, "upkeep-restack-skipped")
        self.assertTrue(skipped)
        self.assertTrue(all(e["base"] == FEAT and "default base" in e["reason"] for e in skipped), skipped)
        self.assertEqual(self.gh("pr", "edit"), [])
        self.assertEqual(self.left(), 3)                                   # no upkeep action spent

    def test_pr_always_on_the_worker_default_base_is_never_restacked(self):
        self.grant()
        self.behind(FEAT)
        self.poll(self.pr(baseRefName=FEAT, isDraft=False))
        self.poll(self.pr(baseRefName=FEAT, isDraft=False, headRefOid=twu.OLDHEAD))
        self.assertEqual((self.queued(), self.gh("api")), ([], []))
        self.assertEqual(len(logged(self, "upkeep-restack-skipped")), 2)  # once per base and head

    def test_main_master_and_githubs_default_are_never_restacked(self):
        for base in ("main", "master", "trunk"):
            with self.subTest(base=base):
                self.grant()
                self.behind(base)
                self.poll(self.pr(baseRefName=base, isDraft=False), default="trunk")
                self.assertEqual(self.queued(), [])

    def test_base_that_is_no_open_prs_head_is_not_restacked(self):
        self.grant()
        self.answers["pr list --repo o/wallet --head release/1 --state merged"] = (0, [])
        self.answers["pr list --repo o/wallet --head release/1 --state open"] = (0, [])
        self.behind("release/1")
        self.poll(self.pr(baseRefName="release/1", isDraft=False))
        self.assertEqual(self.queued(), [])
        [e] = logged(self, "upkeep-restack-skipped")
        self.assertIn("not the head branch of an open pull request", e["reason"])
        self.assertIn("no restack pass", self.events("upkeep")[0]["text"])

    def test_live_cleared_at_the_head_blocks_a_restack_and_is_reported(self):
        self.grant()
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [])
        self.answers["pr list --repo o/wallet --head worker/lower --state open"] = (0, [{"number": 5}])
        self.behind("worker/lower")
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False,
                          reviews={"nodes": [twu.review("alice", f"CLEARED at {HEAD}")]}))
        self.assertEqual(self.queued(), [])
        [e] = logged(self, "upkeep-restack-skipped")
        self.assertIn("CLEARED", e["reason"])
        self.assertIn("CLEARED", self.events("upkeep")[0]["text"])

    def test_stacked_pr_on_an_open_lower_pr_still_restacks(self):
        self.grant()
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [])
        self.answers["pr list --repo o/wallet --head worker/lower --state open"] = (0, [{"number": 5}])
        self.behind("worker/lower")
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False))
        [t] = self.queued()
        self.assertTrue(t["restack_pass"])


class PassStartRestack(tu.PassBase):
    """Bug 1 when the pass starts: decided again from GitHub's live base and reviews."""
    test_merged_base_is_retargeted_before_the_pass = None
    test_open_lower_base_is_left_and_a_default_base_never_restacked = None
    test_restack_onto_a_moved_base_is_refused = None
    test_no_authority_no_retarget = None

    def test_restack_refused_over_a_live_cleared_at_the_head(self):
        self.reviews = [{"author": {"login": "alice"}, "state": "APPROVED", "body": f"CLEARED at {'a' * 40}",
                         "submittedAt": OLD}]
        with self.assertRaises(self.d.Reject) as cm:
            self.pb("worker/other", restack=True)
        self.assertIn("CLEARED", str(cm.exception))
        self.assertIn("refused before it started", self.events("upkeep")[0])

    def test_restack_refused_when_the_base_is_now_the_worker_default(self):
        self.w["default_base"] = {"wallet": FEAT}
        self.open_heads.add(FEAT)                                # even if some PR's head were named so
        with self.assertRaises(self.d.Reject) as cm:
            self.pb(FEAT, restack=True)
        self.assertIn("default base", str(cm.exception))

    def test_restack_refused_when_the_live_base_moved(self):
        d = self.d
        d.fetch_pr = lambda token, up, pr: ({"headRefOid": "a" * 40, "baseRefName": "develop", "reviews": {
            "nodes": []}}, "main", "workeracct", lambda login: True, lambda login: "write")
        with self.assertRaises(d.Reject) as cm:
            self.pb("worker/other", restack=True)
        self.assertIn("default base", str(cm.exception))

    def test_unreadable_reviews_refuse_the_restack(self):
        def boom(*a):
            raise self.d.Reject("no answer")
        self.d.fetch_pr = boom
        with self.assertRaises(self.d.Reject) as cm:
            self.pb("worker/other", restack=True)
        self.assertIn("could not be read", str(cm.exception))


class Gates(unittest.TestCase):
    def test_restackgate(self):
        prot = restackgate.protected_bases("main", FEAT, None, "")
        self.assertEqual(prot, {"main", "master", FEAT})
        self.assertIn("default base", restackgate.blocked(FEAT, prot, True))
        self.assertIn("could not be read", restackgate.blocked("", prot, True))
        self.assertIn("not the head branch", restackgate.blocked("worker/x", prot, False))
        self.assertIn("CLEARED", restackgate.blocked("worker/x", prot, True, "alice"))
        self.assertIsNone(restackgate.blocked("worker/x", prot, True))

    def test_cancelgate(self):
        self.assertIsNone(cancelgate.blocked("T1"))
        self.assertIn("cancelled", cancelgate.blocked("T1", src_gone=True))
        self.assertIn("named", cancelgate.blocked("T1", named=True))
        self.assertIsNone(cancelgate.blocked("T1", backlog_state="active"))
        self.assertIn("cancelled", cancelgate.blocked("T1", backlog_state="cancelled"))
        self.assertIn("revoked", cancelgate.blocked("T1", authority_why="revoked"))


T1 = "T20261130205617-da2cff"
C1 = "C20261130205809-1a6718"


class CancelBeforeStart(WorkerHome):
    """Bug 2: the 20:59 scenario. A restack pass is being prepared (the host-side checks take minutes);
    the cancel request arrives meanwhile. It must win: nothing starts, nothing is spent."""

    def setUp(self):
        super().setUp()
        self.render()
        d = self.d = load_dispatch()
        old = d.workercfg.WORK_DIR                            # in process: the fixture's work_dir dir, as SAS_WORK_DIR says
        d.workercfg.WORK_DIR = self.work_dir
        self.addCleanup(setattr, d.workercfg, "WORK_DIR", old)
        os.makedirs(self.state, exist_ok=True)
        exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 86400))
        with open(d.GRANTS, "w") as fh:
            json.dump({"wallet#7": {"repo": "wallet", "upstream": "acme/wallet", "pr": 7, "branch": "worker/x",
                                    "granted_at": "x", "expires_at": exp, "passes_left": 3, "used": [],
                                    "revoked": None}}, fh)
        self.arrive = None                                # what lands while the start is being prepared

        def plan(main, w, token, task):
            if self.arrive:
                kind, body = self.arrive
                p = os.path.join(self.data, "tasks", kind)
                os.makedirs(p, exist_ok=True)
                with open(os.path.join(p, (C1 if kind == "cancel" else "R20261130205809-aaaaaa") + ".json"), "w") as fh:
                    json.dump(body, fh)
                self.arrive = None
            return {"upstream": "acme/wallet"}
        d.plan_github = plan
        d.resolve_continue = lambda path, task, token, plan: ("worker/x", "origin", None, 7)
        d.fetch_head = lambda *a, **k: "a" * 40
        d.signoff_enabled = lambda: False
        self.cfg, self.w = d.load_config()

    def grant_left(self):
        with open(self.d.GRANTS) as fh:
            return json.load(fh)["wallet#7"]["passes_left"]

    def test_cancel_arriving_during_the_setup_wins(self):
        self.queue({"id": T1, "repo": "wallet", "pr": 7, "restack_pass": True})
        self.arrive = ("cancel", {"task": T1, "reason": "cancel both (restack on non-stacked #1175)"})
        r = self.d.process(T1 + ".json", self.cfg, self.w, {})
        self.assertIsNone(r)
        self.assertIn("- status: cancelled", self.outcome("done", T1))
        self.assertEqual(logged(self, "start"), [])
        self.assertEqual([e["id"] for e in logged(self, "start-cancelled")], [T1])
        self.assertEqual(self.tasks("queue"), [])
        self.assertEqual(self.grant_left(), 3)                        # nothing spent
        self.assertTrue(os.path.exists(os.path.join(self.data, "tasks", "cancel-results", C1 + ".txt")))
        self.assertIsNone(self.prompt())

    def test_revoke_arriving_during_the_setup_stops_the_pass(self):
        self.queue({"id": T1, "repo": "wallet", "pr": 7, "restack_pass": True})
        self.arrive = ("revoke", {"pr": 7, "repo": "wallet"})
        self.assertIsNone(self.d.process(T1 + ".json", self.cfg, self.w, {}))
        self.assertIn("revoked", self.outcome("rejected", T1))
        self.assertEqual(logged(self, "start"), [])
        self.assertIsNone(self.prompt())

    def test_cancel_after_housekeeping_is_applied_before_the_queue_drains(self):
        d = self.d
        self.queue({"id": T1, "repo": "wallet", "pr": 7, "restack_pass": True})
        orig, launched = d.housekeeping, []

        def hk(w, active):
            orig(w, active)                               # the pass's own read: nothing waiting yet
            p = os.path.join(self.data, "tasks", "cancel")
            os.makedirs(p, exist_ok=True)
            with open(os.path.join(p, C1 + ".json"), "w") as fh:
                json.dump({"task": T1, "reason": "late"}, fh)
        d.housekeeping = hk
        d.launch = lambda job, w, active: launched.append(job["tid"])
        d.one_pass({})
        self.assertEqual(launched, [])
        self.assertIn("- status: cancelled", self.outcome("done", T1))

    def test_cancel_by_work_order_stops_a_backlog_part_being_prepared(self):
        d = self.d
        job = {"tid": T1, "task": {"id": T1, "repo": "wallet", "approved_msg": 42}, "src": None,
               "backlog": ("B20261130045151-1ef2e1", 0)}
        d.load_backlogs = lambda: {"B20261130045151-1ef2e1": {"state": "cancelled"}}
        rejected = []
        d.job_reject = lambda job, why: rejected.append(why)
        self.assertTrue(d.cancel_checkpoint(job, self.w, {}, "test"))
        self.assertIn("its backlog was cancelled", rejected[0])
        d.load_backlogs = lambda: {"B20261130045151-1ef2e1": {"state": "active"}}
        d.CANCELLED_IDS.add(T1)                           # named by id while it was neither queued nor running
        self.assertTrue(d.cancel_checkpoint(job, self.w, {}, "test"))
        self.assertIn("named", rejected[1])


class CancelBeforeMergeStep(Host):
    def test_backlog_cancel_waiting_stops_the_merge_step(self):
        self.views = {7: [tu.view(7)]}
        bid = self.train([7])
        steps = []
        self.d.merge_step = lambda b, i, w, now=None: steps.append(i)
        p = os.path.join(self.data, "tasks", "backlog-cancel")
        os.makedirs(p, exist_ok=True)
        with open(os.path.join(p, "x.json"), "w") as fh:
            json.dump({"backlog": bid}, fh)
        self.step()
        self.assertEqual(steps, [])
        self.assertEqual(self.rec(bid)["state"], "cancelled")


if __name__ == "__main__":
    unittest.main()
