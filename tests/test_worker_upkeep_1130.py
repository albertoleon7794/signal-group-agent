"""Harness round 1130, batch B4 (upkeep and GitHub side effects): N1 the upkeep poll reads every live grant
within a bounded number of polls and ends the grant of a merged or closed PR; F18 a merged base is
retargeted before a tip merge, merge or merge/restack pass; G3/G4 restack and enqueue only onto the
default base or a worker/ branch; G1/G2 BASE DRIFT; G9 DIFF JUMP; F15 the merge gate reads the newest run of
each check only; D11 no gh stack link. GitHub is faked in process; nothing reaches the network."""
import json, os, sys, time, unittest

from worker_common import REPO
import test_worker_upkeep as twu
from test_worker_merge import Host, view

sys.path.insert(0, os.path.join(REPO, "worker"))
import merging  # noqa: E402
import pollwork  # noqa: E402
import prwork  # noqa: E402

HEAD = twu.HEAD
EXP = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 86400))


def grant(pr):
    return {"repo": "wallet", "upstream": "o/wallet", "pr": pr, "branch": f"worker/p{pr}", "granted_at": "x",
            "expires_at": EXP, "passes_left": 3, "used": [], "revoked": None}


class FairPoll(twu.Poll):
    """N1: 60 live grants, REVIEW_POLL_MAX (10) read per poll."""

    def grants_many(self, prs):
        with open(self.d.GRANTS, "w") as fh:
            json.dump({prwork.grant_key("wallet", n): grant(n) for n in prs}, fh)

    def poll_many(self, state_of, active=None):
        d, read = self.d, []

        def fetch(token, up, pr):
            read.append(pr)
            prd = self.pr(headRefName=f"worker/p{pr}", isDraft=False, state=state_of(pr))
            return prd, "main", "workeracct", lambda login: True, lambda login: "write"
        d.fetch_pr = fetch
        self.now_t = getattr(self, "now_t", time.time()) + d.REVIEW_POLL + 1
        d.review_poll({"allow_push": True, "repos": {"wallet": self.repo}}, active or {}, now=self.now_t)
        return read

    def test_sixty_open_grants_are_all_read_within_six_polls(self):
        prs = list(range(1001, 1061))
        self.grants_many(prs)
        seen = []
        for _ in range(6):
            r = self.poll_many(lambda n: "OPEN")
            self.assertEqual(len(r), self.d.REVIEW_POLL_MAX)
            seen += r
        self.assertEqual(sorted(seen), prs)                       # each exactly once
        self.assertEqual(sorted(self.poll_many(lambda n: "OPEN")), prs[:10])   # then round again, oldest first

    def test_merged_grants_end_and_stop_starving_the_open_ones(self):
        # The 11-30 state: the first grants by key belong to merged PRs; newer PRs were never read.
        prs = list(range(1001, 1061))
        merged = set(prs[:50])
        self.grants_many(prs)
        seen = set()
        for _ in range(6):
            seen |= set(self.poll_many(lambda n: "MERGED" if n in merged else "OPEN"))
        self.assertEqual(seen, set(prs))
        grants = self.grants()
        for n in prs:
            g = grants[prwork.grant_key("wallet", n)]
            self.assertEqual(bool(g.get("ended")), n in merged, n)
            if n in merged:
                self.assertIn("merged", g["ended_why"])
                self.assertEqual(g["passes_left"], 3)                # the record stays as it was
        for _ in range(3):                                          # only the 10 open PRs from now on
            self.assertEqual(sorted(self.poll_many(lambda n: "OPEN")), prs[50:])

    def test_closed_pr_ends_its_grant_and_live_grant_says_why(self):
        self.grants_many([7])
        self.poll_many(lambda n: "CLOSED")
        g, why = prwork.live_grant(self.grants(), "wallet", 7)
        self.assertIsNone(g)
        self.assertIn("ended", why)
        self.assertIn("closed", why)
        self.assertIn("ended", prwork.grants_text(self.grants()))
        self.assertEqual(self.poll_many(lambda n: "OPEN"), [])
        # A new approval renews it (make_grant replaces the record).
        grants = self.grants()
        prwork.make_grant(grants, "wallet", "o/wallet", 7, "worker/p7", "T1", 1)
        self.assertTrue(prwork.live_grant(grants, "wallet", 7)[0])

    def test_busy_grants_do_not_use_up_the_reads(self):
        prs = list(range(1001, 1016))
        self.grants_many(prs)
        active = {f"T{n}": {"repo": "wallet", "pr": n} for n in prs[:10]}
        self.assertEqual(sorted(self.poll_many(lambda n: "OPEN", active)), prs[10:])

    def grants(self):
        with open(self.d.GRANTS) as fh:
            return json.load(fh)


class Alarms(twu.Poll):
    def test_base_drift_alarms_once_and_not_for_our_own_retarget(self):
        self.grant()
        self.poll(self.pr(isDraft=False, baseRefName="develop"))
        self.poll(self.pr(isDraft=False, baseRefName="main"))      # someone moved it
        [e] = self.events("upkeep")
        self.assertIn("BASE DRIFT: wallet PR #7's base changed from develop to main", e["text"])
        self.poll(self.pr(isDraft=False, baseRefName="main"))
        self.assertEqual(len(self.events("upkeep")), 1)              # once per change
        self.d.note_base("wallet", 7, "develop")                     # ours (or an order's --retarget)
        self.poll(self.pr(isDraft=False, baseRefName="develop"))
        self.assertEqual(len(self.events("upkeep")), 1)

    def test_githubs_retarget_after_the_lower_pr_merged_is_not_drift(self):
        self.grant()
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [])
        self.answers[f"api repos/o/wallet/compare/worker/lower...{HEAD}"] = (0, {"behind_by": 0, "base_commit": {
            "sha": "d" * 40}})
        self.poll(self.pr(isDraft=False, baseRefName="worker/lower"))
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [
            {"number": 5, "headRefName": "worker/lower", "baseRefName": "main", "headRefOid": "e" * 40}])
        self.answers[f"api repos/o/wallet/compare/{'e' * 40}...{HEAD}"] = (0, {"status": "diverged"})
        self.poll(self.pr(isDraft=False, baseRefName="main"))
        self.assertEqual([e for e in self.events("upkeep") if "BASE DRIFT" in e["text"]], [])

    def test_diff_jump_alarms_once(self):
        self.grant()
        self.poll(self.pr(isDraft=False, changedFiles=6))
        self.poll(self.pr(isDraft=False, changedFiles=40))           # big, but under the floor
        self.assertEqual(self.events("upkeep"), [])
        self.poll(self.pr(isDraft=False, changedFiles=900))
        [e] = self.events("upkeep")
        self.assertIn("DIFF JUMP: wallet PR #7 now changes 900 files, up from 40", e["text"])
        self.poll(self.pr(isDraft=False, changedFiles=905))
        self.assertEqual(len(self.events("upkeep")), 1)

    def test_upkeep_retarget_reads_the_base_back_and_is_not_drift(self):
        self.wextra = {"merge_upkeep_repos": ["wallet"]}
        self.grant()
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [
            {"number": 5, "headRefName": "worker/lower", "baseRefName": "develop"}])
        self.answers["pr edit 7"] = (0, "")
        self.answers["pr view 7 --repo o/wallet --json baseRefName"] = (0, {"baseRefName": "develop"})
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False))
        self.assertEqual(len(self.gh("pr", "edit")), 1)
        self.assertEqual(len(self.gh("pr", "view")), 1)              # read back after the mutation
        self.assertEqual([t["merge_pass"] for t in self.queued()], [True])   # retarget then merge, one poll
        self.poll(self.pr(baseRefName="develop", isDraft=False))
        self.assertEqual([e for e in self.events("upkeep") if "BASE DRIFT" in e["text"]], [])


class Helpers(unittest.TestCase):
    def test_diff_jump_and_base_allowed(self):
        self.assertTrue(pollwork.diff_jump(551, 81000))
        self.assertFalse(pollwork.diff_jump(0, 900))
        self.assertFalse(pollwork.diff_jump(10, 99))
        self.assertTrue(pollwork.base_allowed("worker/x", "develop"))
        self.assertTrue(pollwork.base_allowed("develop", "develop"))
        self.assertFalse(pollwork.base_allowed("main", "develop"))
        self.assertTrue(pollwork.base_allowed("main", None))          # unknown default: fails open

    def test_base_drift(self):
        self.assertIsNone(pollwork.base_drift(None, "main", None))
        self.assertIsNone(pollwork.base_drift("main", "main", None))
        self.assertEqual(pollwork.base_drift("develop", "main", None), "develop")
        self.assertIsNone(pollwork.base_drift("develop", "main", "main"))


def run(name, concl, at, wf="DCO"):
    return {"__typename": "CheckRun", "name": name, "workflowName": wf, "status": "COMPLETED", "conclusion": concl,
            "startedAt": at, "completedAt": at}


class LatestRuns(unittest.TestCase):
    """F15: a superseded failed run no longer blocks the merge gate."""

    def test_old_failure_then_newer_pass_is_green(self):
        st, lines = merging.checks_state([run("DCO", "FAILURE", "2026-11-30T08:00:00Z"),
                                          run("DCO", "SUCCESS", "2026-11-30T09:00:00Z"),
                                          run("unit", "SUCCESS", "2026-11-30T09:00:00Z", wf="CI")])
        self.assertEqual(st, "green")
        self.assertEqual(lines, ["DCO: success", "unit: success"])

    def test_old_pass_then_newer_failure_still_fails(self):
        self.assertEqual(merging.checks_state([run("DCO", "SUCCESS", "2026-11-30T08:00:00Z"),
                                               run("DCO", "FAILURE", "2026-11-30T09:00:00Z")])[0], "failed")

    def test_same_name_in_another_workflow_is_another_check(self):
        self.assertEqual(merging.checks_state([run("check", "FAILURE", "2026-11-30T08:00:00Z", wf="A"),
                                               run("check", "SUCCESS", "2026-11-30T09:00:00Z", wf="B")])[0], "failed")

    def test_runs_without_timestamps_are_all_kept(self):
        self.assertEqual(merging.checks_state([{"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"},
                                               {"name": "unit", "status": "COMPLETED", "conclusion": "FAILURE"}])[0],
                         "failed")

    def test_a_newer_run_still_in_progress_is_pending(self):
        newer = {"__typename": "CheckRun", "name": "DCO", "workflowName": "DCO", "status": "IN_PROGRESS",
                 "conclusion": None, "startedAt": "2026-11-30T09:00:00Z", "completedAt": None}
        self.assertEqual(merging.checks_state([run("DCO", "FAILURE", "2026-11-30T08:00:00Z"), newer])[0], "pending")

    def test_judge_merges_after_a_superseded_failure(self):
        v = view(statusCheckRollup=[run("DCO", "FAILURE", "2026-11-30T08:00:00Z"),
                                    run("DCO", "SUCCESS", "2026-11-30T09:00:00Z")])
        self.assertEqual(merging.judge(v, repo="wallet", merge_repos=["wallet"], login="workeracct",
                                       upstream="acme/wallet", has_queue=False)[0], merging.MERGE)


class MergedBase(Host):
    """F18 in a merge train, and G4 at enqueue."""

    def setUp(self):
        super().setUp()
        self.base_now, inner = {}, self.d.gh_run

        def gh_run(token, *args, timeout=60, repo=None):
            a = list(args)
            if a[:2] == ["pr", "list"] and "merged" in a:
                head = a[a.index("--head") + 1]
                return (0, json.dumps([{"number": 5, "headRefName": head, "baseRefName": "main",
                                        "headRefOid": "e" * 40}]) if head == "worker/lower" else "[]")
            if a[:2] == ["pr", "edit"]:
                self.merges.append(a)
                n = int(a[2])
                self.base_now[n] = a[a.index("--base") + 1]
                self.views[n] = [view(n, baseRefName=self.base_now[n])]
                return 0, ""
            if a[:2] == ["pr", "view"]:
                return 0, json.dumps({"baseRefName": self.base_now.get(int(a[2]), "")})
            return inner(token, *args, timeout=timeout, repo=repo)
        self.d.gh_run = gh_run
        self.d.default_branch = lambda path: "main"

    def test_tip_merge_on_a_merged_base_retargets_first(self):
        self.views = {7: [view(7, baseRefName="worker/lower", mergeStateStatus="BEHIND")]}
        bid = self.train([7])
        self.step()
        self.assertEqual([a for a in self.merges if a[:2] == ["pr", "edit"]],
                         [["pr", "edit", "7", "--repo", "acme/wallet", "--base", "main"]])
        self.assertEqual(self.merge_calls(), [])                  # nothing merged onto the stale branch
        self.assertEqual(self.tasks("queue"), [])                 # and no tip merge of it
        self.assertIn("retargeted to main first", self.events("merge")[0])
        self.step()
        self.assertEqual(len(self.merge_calls()), 1)              # judged again against main: merged
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merged")

    def test_enqueue_onto_a_base_other_than_the_default_is_refused(self):
        self.queue_on = True
        self.w["default_base"] = {"wallet": "develop"}
        self.views = {7: [view(7, baseRefName="main")]}
        bid = self.train([7])
        self.step()
        p = self.rec(bid)["parts"][0]
        self.assertEqual(p["state"], "refused")
        self.assertIn("enqueue refused: its base is main", p["reason"])
        self.assertEqual([a for a in self.merges if a[:2] == ["api", "graphql"]], [])

    def test_enqueue_onto_the_default_base_goes_ahead(self):
        self.queue_on = True
        self.w["default_base"] = {"wallet": "develop"}
        self.views = {7: [view(7, baseRefName="develop")]}
        bid = self.train([7])
        self.step()
        self.assertEqual(self.rec(bid)["parts"][0]["phase"], "queued")


class PassBase(Host):
    """F18 and G3 before a merge or restack pass starts."""

    def setUp(self):
        super().setUp()
        self.edits = []
        d = self.d

        def gh_run(token, *args, timeout=60, repo=None):
            a = list(args)
            if a[:2] == ["pr", "list"]:
                head = a[a.index("--head") + 1]
                if "open" in a:
                    return 0, json.dumps([{"number": 6}] if head in self.open_heads else [])
                return 0, json.dumps([{"number": 5, "headRefName": head, "baseRefName": "develop"}]
                                     if head == "worker/lower" else [])
            if a[:2] == ["pr", "edit"]:
                self.edits.append(a)
                return 0, ""
            if a[:2] == ["pr", "view"]:
                return 0, json.dumps({"baseRefName": self.edits[-1][-1] if self.edits else ""})
            return 1, "no answer"
        d.gh_run = gh_run
        d.pass_authority = lambda task, tid=None: ({"granted_at": "x"}, None)
        self.open_heads, self.reviews = {"worker/other"}, []
        d.fetch_pr = lambda token, up, pr: ({"headRefOid": "a" * 40, "baseRefName": "", "reviews": {
            "nodes": self.reviews}}, "main", "workeracct", lambda login: True, lambda login: "write")
        self.plan = {"upstream": "acme/wallet"}
        self.w["default_base"] = {"wallet": "develop"}

    def pb(self, base, restack=False):
        task = {"id": "T1", "repo": "wallet", "pr": 7, "restack_pass" if restack else "merge_pass": True}
        return self.d.pass_base(task, "T20261130120000-abc123", self.repo, "tok", self.plan, self.w, 7, base, restack)

    def test_merged_base_is_retargeted_before_the_pass(self):
        self.assertEqual(self.pb("worker/lower"), "develop")
        self.assertEqual(self.edits, [["pr", "edit", "7", "--repo", "acme/wallet", "--base", "develop"]])
        self.assertEqual(self.d.expected_base("wallet", 7), "develop")

    def test_open_lower_base_is_left_and_a_default_base_never_restacked(self):
        self.assertEqual(self.pb("worker/other", restack=True), "worker/other")
        self.assertEqual(self.pb("develop"), "develop")            # a merge pass onto the default base: as before
        with self.assertRaises(self.d.Reject) as cm:               # hotfix 1130: a restack onto it, never
            self.pb("develop", restack=True)
        self.assertIn("is a default base", str(cm.exception))
        self.assertEqual(self.edits, [])

    def test_restack_onto_a_moved_base_is_refused(self):
        with self.assertRaises(self.d.Reject) as cm:
            self.pb("main", restack=True)
        self.assertIn("restack pass refused", str(cm.exception))
        self.assertEqual(self.pb("main"), "main")                 # a merge pass is not restricted (G3 is restack)
        self.open_heads.add("feature/x")                           # stacked on a non-worker/ PR head: G3 still refuses
        with self.assertRaises(self.d.Reject) as cm:
            self.pb("feature/x", restack=True)
        self.assertIn("rebases only onto develop or a worker/ branch", str(cm.exception))

    def test_no_authority_no_retarget(self):
        self.d.pass_authority = lambda task, tid=None: (None, "revoked")
        with self.assertRaises(self.d.Reject):
            self.pb("worker/lower")
        self.assertEqual(self.edits, [])


class NoStackLink(unittest.TestCase):
    def test_gh_stack_link_is_gone(self):
        with open(os.path.join(REPO, "worker", "dispatch.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("link_stack", src)
        self.assertNotIn('"stack", "link"', src)


if __name__ == "__main__":
    unittest.main()
