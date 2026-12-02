"""Host-side merging (--merge), merge trains, multi-PR orders, standing segment approvals and the default
base per repo (harness decisions of 2026-11-28, items 1 to 4). GitHub is faked in process (gh_json and
gh_run are replaced); nothing reaches the network, the real state, config or work_dir."""
import json, os, subprocess, sys, time, unittest
from unittest import mock

from common import OWNER, reaction_msg
THUMBS = "\U0001F44D"  # noqa: E305
from worker_common import REPO, WorkerHome
from test_worker_parallel import load_dispatch

sys.path.insert(0, os.path.join(REPO, "worker"))
sys.path.insert(0, os.path.join(REPO, "scripts"))
import merging  # noqa: E402
import workercfg  # noqa: E402
import workorder  # noqa: E402

SHA, SHA2 = "a" * 40, "c" * 40
TID = "T20261128120000-abc123"
GREEN = [{"__typename": "CheckRun", "name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"},
         {"__typename": "StatusContext", "context": "lint", "state": "SUCCESS"}]
PENDING = [{"__typename": "CheckRun", "name": "unit", "status": "IN_PROGRESS", "conclusion": None}]
FAILED = [{"__typename": "CheckRun", "name": "unit", "status": "COMPLETED", "conclusion": "FAILURE"}]


def view(n=7, **over):
    v = {"number": n, "state": "OPEN", "isDraft": False, "author": {"login": "workeracct"}, "headRefName": f"worker/T{n}-x",
         "headRefOid": SHA, "baseRefName": "main", "isCrossRepository": False,
         "headRepositoryOwner": {"login": "acme"}, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
         "statusCheckRollup": GREEN, "autoMergeRequest": None}
    v.update(over)
    return v


class Judge(unittest.TestCase):
    def j(self, v, repos=("wallet",), queue=False):
        return merging.judge(v, repo="wallet", merge_repos=list(repos), login="workeracct", upstream="acme/wallet",
                             has_queue=queue)[:2]

    def test_green_clean_own_pr_merges(self):
        self.assertEqual(self.j(view())[0], merging.MERGE)

    def test_repo_not_on_the_allowlist_is_refused(self):
        v, why = self.j(view(), repos=())
        self.assertEqual(v, merging.REFUSE)
        self.assertIn("merge_repos", why)

    def test_wrong_branch_prefix_is_refused(self):
        v, why = self.j(view(headRefName="feat/partner-thing"))
        self.assertEqual(v, merging.REFUSE)
        self.assertIn("not a worker/ branch", why)

    def test_someone_elses_pr_is_refused_even_on_a_wk_branch(self):
        self.assertEqual(self.j(view(author={"login": "partner-dev"}))[0], merging.REFUSE)
        self.assertEqual(self.j(view(isCrossRepository=True, headRepositoryOwner={"login": "mallory"}))[0],
                         merging.REFUSE)
        self.assertEqual(self.j(view(isCrossRepository=True, headRepositoryOwner={"login": "workeracct"}))[0], merging.MERGE)

    def test_pending_and_failed_checks_never_merge(self):
        self.assertEqual(self.j(view(statusCheckRollup=PENDING))[0], merging.WAIT)
        self.assertEqual(self.j(view(statusCheckRollup=GREEN + [{"context": "ci/x", "state": "PENDING"}]))[0],
                         merging.WAIT)
        v, why = self.j(view(statusCheckRollup=GREEN + FAILED))
        self.assertEqual(v, merging.REFUSE)
        self.assertIn("a check failed", why)
        self.assertEqual(self.j(view(statusCheckRollup=[]))[0], merging.WAIT)       # no checks yet: never merged

    def test_draft_closed_and_merged(self):
        self.assertEqual(self.j(view(isDraft=True))[0], merging.REFUSE)
        self.assertEqual(self.j(view(state="CLOSED"))[0], merging.REFUSE)
        self.assertEqual(self.j(view(state="MERGED"))[0], merging.MERGED)

    def test_conflict_or_behind_asks_for_a_tip_merge(self):
        self.assertEqual(self.j(view(mergeable="CONFLICTING", mergeStateStatus="DIRTY"))[0], merging.TIP)
        self.assertEqual(self.j(view(mergeStateStatus="BEHIND"))[0], merging.TIP)

    def test_queue_goes_through_auto_and_protection_is_never_bypassed(self):
        self.assertEqual(self.j(view(mergeStateStatus="BLOCKED"), queue=True)[0], merging.AUTO)
        v, why = self.j(view(mergeStateStatus="BLOCKED"))
        self.assertEqual(v, merging.REFUSE)
        self.assertIn("never bypassed", why)
        self.assertEqual(self.j(view(autoMergeRequest={"enabledAt": "x"}))[0], merging.QUEUED)
        self.assertEqual(self.j(view(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN"))[0], merging.WAIT)

    def test_merge_command(self):
        who = "Bot Dev <bot@example.org>"
        a = merging.merge_args(7, "acme/wallet", SHA, who)
        self.assertEqual(a[:6] + a[8:], ["pr", "merge", "7", "--repo", "acme/wallet", "--merge", "--match-head-commit", SHA])
        self.assertEqual(a[6], "--body")
        self.assertTrue(a[7].endswith("\n\nSigned-off-by: Bot Dev <bot@example.org>"))   # the merge commit's trailer
        self.assertIn("--auto", merging.merge_args(7, "acme/wallet", SHA, who, auto=True))
        self.assertNotIn("--admin", merging.merge_args(7, "acme/wallet", SHA, who, auto=True))
        for bad in ("", "Bot Dev", "<bot@example.org>", "Bot <no-at>"):
            with self.assertRaises(ValueError):          # no identity: no merge (the step refuses)
                merging.merge_args(7, "acme/wallet", SHA, bad)
        self.assertTrue(merging.head_moved("GraphQL: Head branch was modified. Review and try the merge again."))


class Texts(unittest.TestCase):
    def test_named_bases(self):
        nb = merging.named_bases
        self.assertEqual(nb("Open a PR into feat/example-base."), ["feat/example-base"])
        self.assertEqual(nb("task.py submit ... --base develop"), ["develop"])
        self.assertEqual(nb("Merge origin/main into the branch, then rebase onto origin/main."), ["main"])
        self.assertEqual(nb("Target `release-2` with it."), ["release-2"])
        self.assertEqual(nb("Take it into account; keep it against the plan."), [])
        self.assertEqual(nb("Port it into example-farm/example-chart", repos={"example-farm/example-chart"}), [])

    def test_base_mismatch(self):
        self.assertIsNone(merging.base_mismatch("PR into feat/example-base", "feat/example-base"))
        self.assertIn("names base develop", merging.base_mismatch("base: develop", "feat/example-base"))
        self.assertIn("no base", merging.base_mismatch("into main please", None))

    def test_prs_named(self):
        self.assertEqual(merging.prs_named("Merge #7 then #8.", [7, 8]), [])
        self.assertEqual(merging.prs_named("Merge PRs 7, 8 and 9", [7, 8, 9]), [])
        self.assertEqual(merging.prs_named("Merge #7 and #80", [7, 8]), [8])

    def test_config_keys(self):
        w, problems = workercfg.parse({"worker": {"level": "merge", "repos": {}, "merge_repos": ["wallet"],
                                                  "merge_clearance": {"wallet": {"reviewers": ["example-reviewer"]}},
                                                  "default_base": {"example-wallet": "feat/example-base"},
                                                  "segment_max_actions": 5, "segment_hours": 24}})
        self.assertEqual(problems, [])
        self.assertEqual(w["merge_repos"], ["wallet"])
        self.assertEqual(workercfg.default_base(w, "example-wallet"), "feat/example-base")
        self.assertEqual((w["segment_max_actions"], w["segment_hours"]), (5, 24.0))
        _w, problems = workercfg.parse({"worker": {"level": "merge", "repos": {}, "merge_repos": "wallet",
                                                   "default_base": {"x": "a..b"}, "segment_max_actions": 0}})
        self.assertEqual(len(problems), 3, problems)
        w, _p = workercfg.parse({"worker": {"repos": {}}})
        self.assertEqual((w["merge_repos"], w["default_base"], w["segment_max_actions"]), ([], {}, 20))

    def test_backlog_merge_part(self):
        parts = workorder.parse("Work order (backlog):\nPart 1: wallet --pr 7\nFix it.\nPart 2: wallet --pr 7 --merge\n"
                                "Merge it once green.")
        self.assertTrue(parts[1]["merge"])
        self.assertIn("--merge", workorder.describe(parts[1]))
        with self.assertRaises(workorder.Invalid):
            workorder.parse("Work order (backlog):\nPart 1: wallet --pr 7 --merge --model opus\nx")
        with self.assertRaises(workorder.Invalid):
            workorder.parse("Work order (track):\nPart 1: wallet --pr 7 --merge\nx")


class Host(WorkerHome):
    """The dispatcher in process, with GitHub faked."""

    def setUp(self):
        super().setUp()
        d = self.d = load_dispatch()
        os.makedirs(self.state, exist_ok=True)
        self.views, self.queue_on, self.merges, self.merge_answer = {}, False, [], [(0, "")]
        self.in_queue, self.reviews, self.trees, self.last_view = set(), {}, {}, {}
        self.enqueue_answer = [(0, json.dumps({"data": {"enqueuePullRequest": {"mergeQueueEntry": {
            "id": "E1", "state": "QUEUED", "position": 1}}}}))]
        self.w = {"allow_push": True, "repos": {"wallet": self.repo}, "merge_repos": ["wallet"], "max_parallel": 2,
                  "segment_max_actions": 20, "segment_hours": 72.0, "default_base": {}}
        d.gh_token = lambda: "tok"
        d.origin_slug = lambda path: ("acme", "wallet")
        d.repo_path = lambda repo, w: self.repo

        def gh_json(token, *args):
            if args[:2] == ("api", "user"):
                return {"login": "workeracct"}
            if args[:2] == ("api", "graphql"):
                q = args[3]
                if q == "query=" + merging.TREE_QUERY:
                    oid = args[-1].split("=", 1)[1]
                    return {"data": {"repository": {"object": {"oid": oid, "tree": {"oid": self.trees.get(oid, "t-" + oid)}}}}}
                n = int(next(a for a in args if a.startswith("number=")).split("=", 1)[1])
                head = self.last_view.get(n, {}).get("headRefOid", SHA)
                return {"data": {"repository": {
                    "mergeQueue": {"id": "Q1"} if self.queue_on else None,
                    "pullRequest": {"id": f"PR_{n}", "headRefOid": head, "isInMergeQueue": n in self.in_queue,
                                    "mergeQueueEntry": {"state": "QUEUED", "position": 1} if n in self.in_queue else None,
                                    "commits": {"nodes": [{"commit": {"oid": head, "tree": {"oid": self.trees.get(head, "t-" + head)}}}]},
                                    "reviews": {"nodes": self.reviews.get(n, [])}}}}}
            if args[:2] == ("pr", "view"):
                seq = self.views[int(args[2])]
                v = self.last_view[int(args[2])] = seq.pop(0) if len(seq) > 1 else seq[0]
                return v
            raise d.Reject("no fake answer")
        d.gh_json = gh_json

        def gh_run(token, *args, timeout=60, repo=None):
            self.merges.append(list(args))
            if args[:2] == ("api", "graphql"):
                return self.enqueue_answer.pop(0) if len(self.enqueue_answer) > 1 else self.enqueue_answer[0]
            return self.merge_answer.pop(0) if len(self.merge_answer) > 1 else self.merge_answer[0]
        d.gh_run = gh_run
        self.t = time.time()

    def approval(self):
        return {"approval_ts": int(self.t * 1000) - 1000, "kind": "reaction", "how": "👍", "owner": OWNER,
                "source": "ledger"}

    def train(self, prs, merge=True, text=None):
        task = {"id": TID, "repo": "wallet", "approved_msg": 123, ("prs" if len(prs) > 1 else "pr"):
                prs if len(prs) > 1 else prs[0]}
        if merge:
            task["merge"] = True
        return self.d.register_sequence({"tid": TID, "task": task, "src": None, "approval": self.approval(),
                                         "text": text or "Work order: merge " + " ".join(f"#{n}" for n in prs),
                                         "auth_ts": 999}, self.w)

    def step(self, n=1):
        for _ in range(n):
            self.t += self.d.MERGE_POLL + 1
            self.d.merge_parts(self.w, now=self.t)

    def rec(self, bid):
        return self.d.load_backlogs()[bid]

    def events(self, kind):
        ed = os.path.join(self.data, "tasks", "events")
        out = []
        for n in sorted(os.listdir(ed)) if os.path.isdir(ed) else []:
            with open(os.path.join(ed, n)) as fh:
                e = json.load(fh)
            if e["kind"] == kind:
                out.append(e["text"])
        return out

    def merge_calls(self):
        return [a for a in self.merges if a[:2] == ["pr", "merge"]]

    def finish(self, tid, status="done"):
        self.d.write_md("done", tid, status, [("status", status)], [])


class MergeTrain(Host):
    def test_no_worker_identity_means_no_merge(self):
        self.views = {7: [view(7)]}
        with mock.patch.dict(os.environ, {"SW_WORKER_IDENT": "nobody"}):
            bid = self.train([7])
            self.step()
        self.assertEqual(self.merge_calls(), [])
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "refused")

    def test_single_merge_of_a_green_own_pr(self):
        self.views = {7: [view(7)]}
        bid = self.train([7])
        self.step()
        [call] = self.merge_calls()
        self.assertEqual(call[:6] + call[8:], ["pr", "merge", "7", "--repo", "acme/wallet", "--merge",
                                               "--match-head-commit", SHA])
        self.assertEqual(call[6], "--body")                       # GitHub's merge commit is signed off too
        self.assertTrue(call[7].endswith("\n\nSigned-off-by: Test Worker <worker@example.org>"), call[7])
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merged")
        self.assertEqual(self.rec(bid)["state"], "finished")
        [e] = self.events("merge")
        self.assertTrue(e.startswith("MERGED: wallet PR #7"), e)

    def test_not_allowlisted_is_refused_and_reported(self):
        self.w["merge_repos"] = []
        self.views = {7: [view(7)]}
        bid = self.train([7])
        self.step()
        self.assertEqual(self.merge_calls(), [])
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "refused")
        self.assertIn("MERGE REFUSED: wallet PR #7", self.events("merge")[0])

    def test_wrong_prefix_is_refused(self):
        self.views = {7: [view(7, headRefName="partner/feature")]}
        bid = self.train([7])
        self.step()
        self.assertEqual(self.merge_calls(), [])
        self.assertIn("not a worker/ branch", self.rec(bid)["parts"][0]["reason"])

    def test_pending_checks_wait_then_merge_and_a_stuck_check_is_refused(self):
        self.views = {7: [view(7, statusCheckRollup=PENDING), view(7)], 8: [view(8, statusCheckRollup=PENDING)]}
        bid = self.train([7, 8])
        self.step()
        self.assertEqual(self.merge_calls(), [])                 # pending: waits, never merges
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merging")
        self.step()
        self.assertEqual(len(self.merge_calls()), 1)              # green now: merged
        self.step()                                               # PR 8 starts waiting
        self.t += self.d.MERGE_WAIT + 1
        self.step()
        p = self.rec(bid)["parts"][1]
        self.assertEqual(p["state"], "refused")
        self.assertIn("pending", p["reason"])
        self.assertEqual(len(self.merge_calls()), 1)

    def test_head_moved_since_the_checks_is_never_merged_at_the_old_sha(self):
        self.views = {7: [view(7), view(7, headRefOid=SHA2)]}
        self.merge_answer = [(1, "GraphQL: Head branch was modified. Review and try the merge again."), (0, "")]
        bid = self.train([7])
        self.step()
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merging")
        self.assertEqual(self.events("merge"), [])
        self.step()
        calls = self.merge_calls()
        self.assertEqual([c[-1] for c in calls], [SHA, SHA2])      # each at the head its checks were read with
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merged")

    def enqueue_calls(self):
        return [a for a in self.merges if a[:2] == ["api", "graphql"] and "enqueuePullRequest" in a[3]]

    def test_merge_queue_is_joined_with_enqueue_pinned_to_the_head(self):
        self.queue_on = True
        self.views = {7: [view(7, mergeStateStatus="BLOCKED"), view(7, state="MERGED")], 8: [view(8)]}
        bid = self.train([7, 8])
        self.step()
        self.assertEqual(self.merge_calls(), [])                  # never gh pr merge --auto with a queue
        [call] = self.enqueue_calls()
        self.assertIn("id=PR_7", call)
        self.assertIn("sha=" + SHA, call)                         # expectedHeadOid: the head the checks were read on
        self.assertIn("expectedHeadOid: $sha", call[3])
        self.assertNotIn("--admin", call)
        p = self.rec(bid)["parts"][0]
        self.assertEqual((p["phase"], p["enqueued"]), ("queued", SHA))
        self.assertIn("MERGE QUEUED", self.events("merge")[0])
        self.step()                                               # the queue merged it
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merged")
        self.assertTrue(any("through its merge queue" in e for e in self.events("merge")))
        self.step()
        self.assertEqual(len(self.enqueue_calls()), 2)            # only then the next PR is enqueued
        self.assertEqual(self.merge_calls(), [])

    def test_conflict_queues_a_tip_merge_then_the_train_resumes(self):
        self.views = {7: [view(7)], 8: [view(8, mergeable="CONFLICTING", mergeStateStatus="DIRTY"),
                                        view(8, headRefOid=SHA2)]}
        bid = self.train([7, 8])
        self.step(2)
        p = self.rec(bid)["parts"][1]
        self.assertEqual((p["state"], p["phase"], p["tip_merges"]), ("merging", "tip-merge", 1))
        with open(os.path.join(self.data, "tasks", "queue", p["tip_task"] + ".json")) as fh:
            q = json.load(fh)
        self.assertEqual(q, {"id": p["tip_task"], "repo": "wallet", "pr": 8, "merge_pass": True, "by": bid,
                             "submitted_at": q["submitted_at"]})
        self.assertTrue(any("MERGE TRAIN: wallet PR #8" in e for e in self.events("merge")))  # same-second ids: any order
        # the queued tip merge runs under the train's authority, and only that one
        auth, _why = self.d.pass_authority(q, p["tip_task"])
        self.assertEqual(auth["branch"], "worker/T8-x")
        self.assertIsNone(self.d.pass_authority(dict(q, pr=9), p["tip_task"])[0])
        self.step()                                               # still running: nothing happens
        self.assertEqual(len(self.merge_calls()), 1)
        self.finish(p["tip_task"])
        self.step()
        calls = self.merge_calls()
        self.assertEqual(calls[-1][-1], SHA2)                     # merged at the tip-merged head
        self.assertEqual(self.rec(bid)["state"], "finished")

    def test_single_order_train_tip_merge_is_accepted_under_its_own_approval(self):
        # Regression (WO-45, --pr N --merge): the dispatcher rejected the train's own conflict tip merge
        # with "by is only for an order under a segment approval".
        self.views = {7: [view(7, mergeable="CONFLICTING", mergeStateStatus="DIRTY"), view(7, headRefOid=SHA2)]}
        bid = self.train([7])
        self.step()
        p = self.rec(bid)["parts"][0]
        self.assertEqual((p["state"], p["phase"]), ("merging", "tip-merge"))
        with open(os.path.join(self.data, "tasks", "queue", p["tip_task"] + ".json"), "rb") as fh:
            raw = fh.read()
        t = self.d.parse_task(raw, p["tip_task"], self.w)           # no Reject
        self.assertEqual((t["merge_pass"], t["by"]), (True, bid))
        auth, why = self.d.pass_authority(t, p["tip_task"])
        self.assertIsNotNone(auth, why)
        self.assertEqual(auth["by"], bid)
        for bad in (dict(t, by="not-a-backlog"), dict(t, merge_pass=None, review_pass=True)):
            bad = {k: v for k, v in bad.items() if v is not None}
            with self.assertRaises(self.d.Reject, msg=bad):         # "by" stays merge-pass only and well formed
                self.d.parse_task(json.dumps(bad).encode(), p["tip_task"], self.w)
        self.finish(p["tip_task"])
        self.step()
        self.assertEqual(self.merge_calls()[-1][-1], SHA2)
        self.assertEqual(self.rec(bid)["state"], "finished")

    def test_a_failed_tip_merge_stops_the_train(self):
        self.views = {7: [view(7, mergeStateStatus="BEHIND")], 8: [view(8)]}
        bid = self.train([7, 8])
        self.step()
        tip = self.rec(bid)["parts"][0]["tip_task"]
        self.finish(tip, "failed")
        self.step(2)
        parts = self.rec(bid)["parts"]
        self.assertEqual((parts[0]["state"], parts[1]["state"]), ("refused", "skipped"))
        self.assertEqual(self.merge_calls(), [])

    def test_a_refusal_stops_the_rest_of_the_train(self):
        self.views = {7: [view(7, statusCheckRollup=FAILED)], 8: [view(8)]}
        bid = self.train([7, 8])
        self.step(2)
        parts = self.rec(bid)["parts"]
        self.assertEqual((parts[0]["state"], parts[1]["state"]), ("refused", "skipped"))
        self.assertIn("The train stops here: PR #8", self.events("merge")[0])
        self.assertEqual(self.merge_calls(), [])

    def test_order_checks(self):
        d = self.d
        appr = self.approval()
        with self.assertRaises(d.Reject):                         # a work order must carry --merge
            d.spec_allows({"pr": 7, "merge": True}, "Work order: land #7", appr)
        with self.assertRaises(d.Reject):                         # every PR named
            d.spec_allows({"prs": [7, 8], "merge": True}, "Work order: --merge #7", appr)
        d.spec_allows({"prs": [7, 8], "merge": True}, "Work order: --merge #7 then #8", appr)
        d.spec_allows({"pr": 7, "merge": True}, "please merge #7 once it is green", None)
        for bad in ({"id": TID, "repo": "wallet", "owner_ts": 1, "merge": True, "branch": "worker/x"},
                    {"id": TID, "repo": "wallet", "owner_ts": 1, "prs": [7, 7]},
                    {"id": TID, "repo": "wallet", "owner_ts": 1, "prs": [7], "pr": 7},
                    {"id": TID, "repo": "wallet", "owner_ts": 1, "ready": True, "pr": 7},
                    {"id": TID, "repo": "wallet", "pr": 7, "review_pass": True, "by": "B20261128120000-abcdef"},
                    {"id": TID, "repo": "wallet", "segment": "B20261128120000-abcdef", "pr": 7, "merge": True,
                     "ready": True}):
            with self.assertRaises(d.Reject, msg=bad):
                d.parse_task(json.dumps(bad).encode(), TID, self.w)


class MultiPR(Host):
    def setUp(self):
        super().setUp()
        self.jobs = []

        def launch(job, w, active):
            self.jobs.append(job)
            active[job["tid"]] = {"repo": job["task"]["repo"], "pr": job["task"].get("pr"), "branch": "worker/x"}
            return self.d.STARTED
        self.d.launch = launch

    def test_one_task_per_pr_in_sequence_each_on_its_own_pr(self):
        bid = self.train([7, 8, 9], merge=False, text="Work order: fix the docs on #7, #8 and #9")
        active = {}
        self.d.backlog_start({}, self.w, active)
        [j1] = self.jobs
        self.assertEqual(j1["task"]["pr"], 7)
        self.assertNotIn("prs", j1["task"])                       # one PR: its push scope is that PR's branch only
        self.assertEqual(j1["sequence_ctx"]["k"], 1)
        active.clear()
        self.d.backlog_start({}, self.w, active)                  # part 1 still running: part 2 waits
        self.assertEqual(len(self.jobs), 1)
        self.d.backlog_part_finished(j1, "done", "worker/T7-x", True)
        self.d.backlog_start({}, self.w, active)
        self.assertEqual([j["task"]["pr"] for j in self.jobs], [7, 8])
        self.d.backlog_part_finished(self.jobs[1], "failed", "worker/T8-x", False)
        active.clear()
        self.d.backlog_start({}, self.w, active)
        self.assertEqual(len(self.jobs), 2)                       # a failed part stops the sequence
        self.assertEqual(self.rec(bid)["parts"][2]["state"], "skipped")
        p = self.d.build_prompt(TID, "wallet", self.repo, "fix the docs on #7, #8 and #9", 1, None, True, "worker/T8-x",
                                nonce="n", ctx=dict(self.jobs[1].get("sequence_ctx") and
                                                    {"sequence": self.jobs[1]["sequence_ctx"]}))
        self.assertIn("this task is PR #8 only (2 of 3)", p)
        self.assertIn("never merge a pull request yourself", p)


class Segment(Host):
    BID = "B20261128120000-abcdef"

    def setUp(self):
        super().setUp()
        self.seg = merging.new_segment(self.t - 3600, max_actions=3)
        self.seg["prs"] = [7]
        self.d.save_backlog({"id": self.BID, "approved_msg": 123, "state": "active", "registered_at": "x",
                             "approval": self.approval(), "expires_at": self.seg["expires_at"], "text": "plan",
                             "parts": [{"n": 1, "repo": "wallet", "pr": 7, "text": "x", "state": "failed"}],
                             "segment": self.seg})
        grants = {}
        g = self.d.prwork.make_grant(grants, "wallet", "acme/wallet", 7, "worker/T7-x", "T1", 123)
        self.d.segment_link({"backlog": self.BID}, g, 7)
        self.d.prwork.save_grants(self.d.GRANTS, grants)

    def order(self, tid="T20261128130000-aaaaaa", **kw):
        t = {"id": tid, "repo": "wallet", "segment": self.BID, **kw}
        q = os.path.join(self.data, "tasks", "queue")
        os.makedirs(q, exist_ok=True)
        with open(os.path.join(q, tid + ".json"), "w") as fh:
            json.dump(t, fh)
        self.d.process(tid + ".json", {}, self.w, {})
        for state in ("done", "rejected"):
            p = os.path.join(self.data, "tasks", state, tid + ".md")
            if os.path.exists(p):
                with open(p) as fh:
                    return state, fh.read()
        return None, None

    def grant(self):
        return self.d.prwork.load_grants(self.d.GRANTS)["wallet#7"]

    def test_link_makes_the_grant_part_of_the_segment(self):
        g = self.grant()
        self.assertEqual(g["segment"], self.BID)
        self.assertLessEqual(self.d.prwork.parse_iso(g["expires_at"]), self.d.prwork.parse_iso(self.seg["expires_at"]))

    def test_segment_merge_of_its_own_pr_needs_no_new_approval(self):
        state, md = self.order(pr=7, merge=True)
        self.assertEqual(state, "done", md)
        [sid] = [k for k, b in self.d.load_backlogs().items() if b.get("under_segment") == self.BID]
        self.views = {7: [view(7)]}
        self.step()
        self.assertEqual(len(self.merge_calls()), 1)
        self.assertEqual([a["what"] for a in self.rec(self.BID)["segment"]["actions"]], ["merge"])

    def test_out_of_scope_pr_is_refused(self):
        state, md = self.order(pr=99, merge=True)
        self.assertEqual(state, "rejected")
        self.assertIn("out of scope", md)

    def test_ready_flip_and_reland_count_and_the_cap_ends_it(self):
        self.views = {7: [{"state": "OPEN", "headRefName": "worker/T7-x", "isDraft": True}]}
        self.assertEqual(self.order(pr=7, ready=True)[0], "done")
        self.assertEqual(self.merges[-1][:3], ["pr", "ready", "7"])
        self.assertEqual(self.order("T20261128130000-fedcba", reland=1)[0], "done")
        self.assertEqual(self.rec(self.BID)["parts"][0]["state"], "pending")
        self.assertTrue(self.d.spend("wallet", 7, "ready after CLEARED"))      # a grant action counts too: 3 of 3
        self.assertTrue(self.grant()["revoked"])                               # the cap ended the linked grant
        state, md = self.order("T20261128130000-cccccc", pr=7, ready=True)
        self.assertEqual(state, "rejected")
        self.assertIn("used up", md)

    def test_a_prs_or_merge_order_is_not_a_segment_and_the_refusal_says_so(self):
        # Item 2 (WO-47): a --prs order's B-id is not a segment; the refusal names the rule and the way out.
        for i, (prs, merge) in enumerate((([7, 8], False), ([7, 8], True), ([7], True))):
            bid = self.train(prs, merge=merge)
            self.BID = bid
            state, md = self.order(f"T20261128130000-eeeee{i}", pr=7, merge=True)
            self.assertEqual(state, "rejected", md)
            self.assertIn("segments are backlogs and tracks only", md)
            self.assertIn("--pr N --merge", md)
        self.assertEqual(self.merge_calls(), [])

    def test_expired_segment_refuses(self):
        def fn(b):
            b["segment"]["expires_at"] = "2020-01-01T00:00:00Z"
        self.d.update_backlog(self.BID, fn)
        state, md = self.order(pr=7, merge=True)
        self.assertEqual(state, "rejected")
        self.assertIn("expired", md)

    def test_stop_revokes_at_once(self):
        self.order(pr=7, merge=True)
        self.d.cancel_backlog(self.BID)
        b = self.rec(self.BID)
        self.assertTrue(b["segment"]["revoked"])
        self.assertTrue(self.grant()["revoked"])
        subs = [s for s in self.d.load_backlogs().values() if s.get("under_segment") == self.BID]
        self.assertEqual([s["state"] for s in subs], ["cancelled"])           # its pending merge stops too
        self.assertTrue(os.listdir(os.path.join(self.data, "tasks", "revoke")))   # running passes are stopped
        state, md = self.order("T20261128130000-dddddd", pr=7, ready=True)
        self.assertEqual(state, "rejected")
        self.assertIn("revoked", md)
        self.assertIn("SEGMENT", self.events("segment")[-1])

    def test_daily_digest(self):
        d = self.d
        self.assertIsNone(d.daily_digest(now=self.t))             # the first call starts the clock
        d.record_action({"segment": self.BID, "repo": "wallet", "pr": 7, "what": "merge",
                         "at": d.prwork.now_iso(self.t + 10)})
        self.assertIsNone(d.daily_digest(now=self.t + 3600))       # not a day yet
        text = d.daily_digest(now=self.t + 86401)
        self.assertIn("DAILY DIGEST", text)
        self.assertIn("PR #7 merge", text)
        self.assertEqual(len(self.events("digest")), 1)


class DefaultBase(Host):
    def guard(self, text, **task):
        t = dict({"id": TID, "repo": "wallet", "owner_ts": 1}, **task)
        return self.d.default_base_guard(t, text, self.w, self.repo)

    def test_default_base_is_used_and_a_mismatch_refused(self):
        self.w["default_base"] = {"wallet": "feat/example-base"}
        self.assertEqual(self.guard("Fix it; PR into feat/example-base")["base"], "feat/example-base")
        self.assertEqual(self.guard("Fix the README.")["base"], "feat/example-base")
        with self.assertRaises(self.d.Reject) as cm:
            self.guard("Fix it and open the PR against develop.")
        self.assertIn("names base develop", str(cm.exception))
        with self.assertRaises(self.d.Reject):
            self.guard("PR into feat/example-base", base="develop")
        self.assertNotIn("base", self.guard("into develop", pr=7))          # a continued PR keeps its base

    def test_no_default_compares_with_origin_head(self):
        self.d.default_branch = lambda path: "main"
        self.assertNotIn("base", self.guard("open a PR into main"))
        with self.assertRaises(self.d.Reject):
            self.guard("open a PR into develop")


class TaskPyOrders(WorkerHome):
    def run_task(self, *args):
        return subprocess.run([sys.executable, "-B", self.path("task.py"), *args], env=self.env, capture_output=True,
                              text=True, timeout=30)

    def queued(self):
        q = os.path.join(self.data, "tasks", "queue")
        out = []
        for n in sorted(os.listdir(q)) if os.path.isdir(q) else []:
            with open(os.path.join(q, n)) as fh:
                out.append(json.load(fh))
        return out

    def test_segment_order_and_revoke(self):
        r = self.run_task("submit", "--segment", "B20261128120000-abcdef", "--repo", "wallet", "--pr", "7", "--merge")
        self.assertEqual(r.returncode, 0, r.stderr)
        [t] = self.queued()
        self.assertEqual({k: t[k] for k in ("repo", "segment", "pr", "merge")},
                         {"repo": "wallet", "segment": "B20261128120000-abcdef", "pr": 7, "merge": True})
        r = self.run_task("submit", "--segment", "B20261128120000-abcdef", "--repo", "wallet", "--pr", "7",
                          "--ready", "--merge")
        self.assertNotEqual(r.returncode, 0)
        r = self.run_task("revoke-segment", "B20261128120000-abcdef")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.listdir(os.path.join(self.data, "tasks", "backlog-cancel")))

    def test_merge_and_multi_pr_submit(self):
        msg = self.now() - 60_000
        with open(self.path("sent.jsonl"), "a") as fh:
            fh.write(json.dumps({"ts": msg, "at": "x", "recipients": [OWNER], "group": None, "message":
                                 "WO-1: land them\n\nWork order:\nwallet --prs 7,8 --merge: merge #7 then #8",
                                 "edit_of": None, "results": [{"uuid": OWNER, "type": "SUCCESS"}]}) + "\n")
        self.write_messages(reaction_msg(OWNER, THUMBS, msg, ts=msg + 1000))
        r = self.run_task("submit", "--approved-msg", str(msg), "--repo", "wallet", "--prs", "7,8", "--merge")
        self.assertEqual(r.returncode, 0, r.stderr)
        [t] = self.queued()
        self.assertEqual((t["prs"], t["merge"]), ([7, 8], True))
        r = self.run_task("submit", "--approved-msg", str(msg), "--repo", "wallet", "--prs", "7,8", "--pr", "7")
        self.assertNotEqual(r.returncode, 0)



# A stateful stand-in for gh, run as a real subprocess through the dispatcher's own gh_json / gh_run: the PR's
# head lives in <dir>/head; when <dir>/move-after-gate exists, the head moves to its content right after the
# dispatcher's gate read (after both reads that the checks were judged on, before the merge or enqueue). A merge
# or enqueue pinned to a sha that is no longer the head is refused, as GitHub refuses it.
RACE_GH = """#!/usr/bin/env python3
import json, os, sys
d = @DIR@
args = sys.argv[1:]
with open(os.path.join(d, "calls"), "a") as fh:
    fh.write(json.dumps(args) + "\\n")
head = open(os.path.join(d, "head")).read().strip()
queue = os.path.exists(os.path.join(d, "queue"))
if args[:2] == ["api", "user"]:
    print(json.dumps({"login": "workeracct"})); sys.exit(0)
if args[:2] == ["pr", "view"]:
    v = json.load(open(os.path.join(d, "view.json")))
    v["headRefOid"] = head
    print(json.dumps(v)); sys.exit(0)
if args[:2] == ["api", "graphql"] and "enqueuePullRequest" in args[3]:
    sha = next(a for a in args if a.startswith("sha=")).split("=", 1)[1]
    if sha != head:
        print(json.dumps({"errors": [{"message": "Expected head oid does not match the pull request's head"}]}))
        sys.exit(1)
    print(json.dumps({"data": {"enqueuePullRequest": {"mergeQueueEntry": {"id": "E1", "state": "QUEUED",
                                                                          "position": 1}}}}))
    sys.exit(0)
if args[:2] == ["api", "graphql"]:
    print(json.dumps({"data": {"repository": {
        "mergeQueue": {"id": "Q1"} if queue else None,
        "pullRequest": {"id": "PR_7", "headRefOid": head, "isInMergeQueue": False, "mergeQueueEntry": None,
                        "commits": {"nodes": [{"commit": {"oid": head, "tree": {"oid": "t-" + head}}}]},
                        "reviews": {"nodes": []}}}}}))
    mv = os.path.join(d, "move-after-gate")
    if os.path.exists(mv):
        new = open(mv).read().strip()
        os.remove(mv)
        open(os.path.join(d, "head"), "w").write(new)
    sys.exit(0)
if args[:2] == ["pr", "merge"]:
    sha = args[args.index("--match-head-commit") + 1]
    if sha != head:
        sys.stderr.write("GraphQL: Head branch was modified. Review and try the merge again. (mergePullRequest)\\n")
        sys.exit(1)
    open(os.path.join(d, "merged"), "w").write(sha)
    sys.exit(0)
sys.stderr.write("race gh: no answer for " + " ".join(args) + "\\n")
sys.exit(1)
"""


class HeadMovedRace(Host):
    """The head-moved merge refusal (the agent's report, section 4: not testable by a work order, it needs a
    race). The head moves between the dispatcher's check and its merge; gh is a stateful fake binary, called
    through the dispatcher's real gh_json / gh_run, so the pinned sha is what reaches gh's argv."""

    def setUp(self):
        super().setUp()
        import types
        fresh = load_dispatch()                       # Host replaced gh_json / gh_run: put the real ones back
        for name in ("gh_json", "gh_run"):
            f = getattr(fresh, name)
            g = types.FunctionType(f.__code__, vars(self.d), name, f.__defaults__, f.__closure__)
            g.__kwdefaults__ = f.__kwdefaults__
            setattr(self.d, name, g)
        self.race = os.path.join(self.data, "..", "race-gh")
        os.makedirs(self.race)
        gh = os.path.join(self.race, "gh")
        with open(gh, "w") as fh:
            fh.write(RACE_GH.replace("@DIR@", repr(self.race)))
        os.chmod(gh, 0o755)
        self.d.GH = gh
        self.put("head", SHA)
        self.put("move-after-gate", SHA2)

    def put(self, name, text):
        with open(os.path.join(self.race, name), "w") as fh:
            fh.write(text)

    def race_calls(self):
        with open(os.path.join(self.race, "calls")) as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def test_merge_pinned_to_the_checked_sha_is_refused_when_the_head_moved(self):
        self.put("view.json", json.dumps(view(7)))
        bid = self.train([7])
        self.step()
        merges = [c for c in self.race_calls() if c[:2] == ["pr", "merge"]]
        self.assertEqual(len(merges), 1)
        self.assertEqual(merges[0][merges[0].index("--match-head-commit") + 1], SHA)   # the sha the checks were read on
        self.assertNotIn("--admin", merges[0])
        self.assertFalse(os.path.exists(os.path.join(self.race, "merged")))             # GitHub refused it
        p = self.rec(bid)["parts"][0]
        self.assertEqual((p["state"], p["phase"]), ("merging", "checks"))              # not merged, not refused
        self.assertEqual(self.events("merge"), [])                                     # no MERGED report
        self.step()                                                                     # re-checked at the new head
        merges = [c for c in self.race_calls() if c[:2] == ["pr", "merge"]]
        self.assertEqual([m[m.index("--match-head-commit") + 1] for m in merges], [SHA, SHA2])
        with open(os.path.join(self.race, "merged")) as fh:
            self.assertEqual(fh.read(), SHA2)
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merged")
        [e] = self.events("merge")
        self.assertIn(SHA2[:12], e)
        self.assertNotIn(SHA[:12], e)

    def test_enqueue_pinned_to_the_checked_sha_is_refused_when_the_head_moved(self):
        self.put("view.json", json.dumps(view(7, mergeStateStatus="BLOCKED")))
        self.put("queue", "")
        bid = self.train([7])
        self.step()
        enq = [c for c in self.race_calls() if c[:2] == ["api", "graphql"] and "enqueuePullRequest" in c[3]]
        self.assertEqual([c[-1] for c in enq], ["sha=" + SHA])
        p = self.rec(bid)["parts"][0]
        self.assertEqual((p["state"], p["phase"]), ("merging", "checks"))
        self.assertNotIn("enqueued", p)
        self.step()
        enq = [c for c in self.race_calls() if c[:2] == ["api", "graphql"] and "enqueuePullRequest" in c[3]]
        self.assertEqual([c[-1] for c in enq], ["sha=" + SHA, "sha=" + SHA2])
        p = self.rec(bid)["parts"][0]
        self.assertEqual((p["phase"], p["enqueued"]), ("queued", SHA2))
        self.assertEqual([c for c in self.race_calls() if c[:2] == ["pr", "merge"]], [])


if __name__ == "__main__":
    unittest.main()
