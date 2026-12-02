"""Event-driven PR upkeep (harness round 3a): the grant every approved PR gets, CLEARED reviews
marked ready on the host, a merged base PR retargeted and merged forward, a moved lower PR merged
upward, the per-PR cap and revoke. GitHub is a fake gh; origin a local bare repo (stage A)."""
import json, os, re

from test_worker_review_pass import PRWork, REVIEW
from test_worker_stage_a import PR_BRANCH, TID

PENDING = [{"name": "unit", "state": "PENDING", "bucket": "pending", "link": "l"}]


class GrantAfterPush(PRWork):
    def test_grant_is_made_even_while_ci_is_still_pending(self):
        # Regression: the CI poll called side_jobs() with a stray argument, so a push whose checks
        # were still pending raised before the grant was written, and no approved PR got one.
        self.github(pr=self.pr(), extra=[("pr checks 7 --repo acme/wallet", PENDING, 8),
                                         ("pr list --repo acme/wallet --head",
                                          [{"number": 7, "headRefName": PR_BRANCH}], 0),
                                         ("api graphql", REVIEW, 0)])
        self.mode("commit", "push")
        self.queue({"id": TID, "approved_msg": self.approve(), "repo": "wallet", "pr": 7})
        self.dispatch()
        md = self.outcome("done", TID)
        self.assertIn("- standing approval: upkeep on PR #7", md)
        self.assertIn("still pending after the bounded wait", md)
        self.assertIn("wallet#7", self.grants())


# ------------------------------------------------------------------ the poll, in process

import time  # noqa: E402

import test_worker_parallel as twp  # noqa: E402  (its helpers; not its tests)

HEAD = "a" * 40
OLDHEAD = "b" * 40
WRITE = {"alice": "write", "bob": "maintain", "mallory": "read", "workeracct": "admin"}


def review(author, body, state="APPROVED", rid=1, at=None):
    return {"databaseId": rid, "author": {"login": author}, "state": state, "body": body,
            "submittedAt": at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "url": f"u{rid}",
            "commit": {"oid": HEAD}}


class Poll(twp.SideJobs):
    wextra = {}                                   # extra worker config for the poll
    test_review_poll_queues_a_pass_after_the_debounce = None
    test_review_poll_needs_a_live_grant = None
    test_idle_alarm_fires_once_repeats_and_rearms = None
    test_queued_work_is_not_idle = None

    def setUp(self):
        super().setUp()
        self.calls, self.answers = [], {}
        d = self.d
        d.gh_token = lambda: "tok"

        def gh_run(token, *args, timeout=60):
            self.calls.append(list(args))
            for prefix, (code, out) in self.answers.items():
                if " ".join(args).startswith(prefix):
                    return code, out if isinstance(out, str) else json.dumps(out)
            return 1, "no answer"
        d.gh_run = gh_run

    def pr(self, **over):
        p = {"state": "OPEN", "isDraft": True, "headRefName": "worker/x", "headRefOid": HEAD, "baseRefName": "main",
             "commits": {"nodes": []}, "reviewThreads": {"nodes": []}, "reviews": {"nodes": []},
             "comments": {"nodes": []}}
        p.update(over)
        return p

    def poll(self, prd, default="main", now=None):
        d = self.d
        d.fetch_pr = lambda token, up, pr: (prd, default, "workeracct",
                                            lambda login: WRITE.get(login) in ("write", "maintain", "admin"),
                                            lambda login: WRITE.get(login, "none"))
        self.now_t = (getattr(self, "now_t", time.time()) + d.REVIEW_POLL + 1) if now is None else now
        d.review_poll(dict({"allow_push": True, "auto_review_passes": True, "level": "upkeep", "repos": {"wallet": self.repo}}, **self.wextra), {}, now=self.now_t)

    def gh(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]

    def left(self):
        with open(self.d.GRANTS) as fh:
            return json.load(fh)["wallet#7"]["passes_left"]

    def queued(self):
        out = []
        for n in self.tasks("queue"):
            with open(os.path.join(self.data, "tasks", "queue", n)) as fh:
                out.append(json.load(fh))
        return out


class Cleared(Poll):
    def test_cleared_at_the_head_marks_ready_on_the_host(self):
        self.grant()
        self.answers["pr ready 7"] = (0, "")
        self.poll(self.pr(reviews={"nodes": [review("alice", f"CLEARED at {HEAD}\n\nLooks good.")]}))
        self.assertEqual(self.gh("pr", "ready"), [["pr", "ready", "7", "--repo", "o/wallet"]])
        self.assertEqual(self.left(), 2)
        [e] = self.events("upkeep")
        self.assertIn("PR UPKEEP: marked wallet PR #7 ready for review (host-side gh pr ready, no worker run): "
                      f"alice cleared it at {HEAD[:12]}", e["text"])
        self.assertEqual(self.queued(), [])                     # no model run, and no review pass for it
        self.poll(self.pr(reviews={"nodes": [review("alice", f"CLEARED at {HEAD}")]}))
        self.assertEqual(len(self.gh("pr", "ready")), 1)        # once per review

    def test_what_does_not_clear(self):
        self.grant()
        for name, prd in (
                ("wrong sha", self.pr(reviews={"nodes": [review("alice", f"CLEARED at {'c' * 40}")]})),
                ("head moved", self.pr(reviews={"nodes": [review("alice", f"CLEARED at {OLDHEAD}")]})),
                ("read-only reviewer", self.pr(reviews={"nodes": [review("mallory", f"CLEARED at {HEAD}")]})),
                ("the token's own account", self.pr(reviews={"nodes": [review("workeracct", f"CLEARED at {HEAD}")]})),
                ("changes requested", self.pr(reviews={"nodes": [review("alice", f"CLEARED at {HEAD}",
                                                                        state="CHANGES_REQUESTED")]})),
                ("not the first line", self.pr(reviews={"nodes": [review("alice", f"Nice.\nCLEARED at {HEAD}")]})),
                ("short sha", self.pr(reviews={"nodes": [review("alice", f"CLEARED at {HEAD[:12]}")]})),
                ("a conversation comment", self.pr(comments={"nodes": [
                    {"author": {"login": "alice"}, "body": f"CLEARED at {HEAD}", "createdAt": "2026-11-27T00:00:00Z",
                     "url": "c"}]}))):
            with self.subTest(name=name):
                self.poll(prd)
                self.assertEqual(self.gh("pr", "ready"), [], name)
        self.assertEqual(self.left(), 3)

    def test_already_ready_or_revoked(self):
        self.grant()
        self.poll(self.pr(isDraft=False, reviews={"nodes": [review("alice", f"CLEARED at {HEAD}")]}))
        self.assertEqual(self.gh("pr", "ready"), [])
        self.grant(revoked="2026-01-01T00:00:00Z")
        self.poll(self.pr(reviews={"nodes": [review("bob", f"CLEARED at {HEAD}", rid=2)]}))
        self.assertEqual(self.gh("pr", "ready"), [])            # revoked: the poll skips it entirely

    def test_a_cleared_review_is_not_a_change_request(self):
        self.grant()
        self.poll(self.pr(isDraft=False, reviews={"nodes": [review("alice", f"CLEARED at {HEAD}",
                                                                   at="2020-01-01T00:00:00Z")]}),
                  now=time.time() + 10_000)
        self.assertEqual(self.queued(), [])


class Stack(Poll):
    """A repo without native stacked PRs (worker.merge_upkeep_repos): the old merge-the-base upkeep."""
    wextra = {"merge_upkeep_repos": ["wallet"]}

    def test_base_pr_merged_retargets_then_queues_a_merge_pass(self):
        self.grant()
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [
            {"number": 5, "headRefName": "worker/lower", "baseRefName": "develop"}])
        self.answers["pr edit 7"] = (0, "")
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False))
        self.assertEqual(self.gh("pr", "edit"), [["pr", "edit", "7", "--repo", "o/wallet", "--base", "develop"]])
        [t] = self.queued()
        self.assertEqual((t["merge_pass"], t["pr"], t["repo"]), (True, 7, "wallet"))
        self.assertEqual(self.left(), 2)                        # the retarget; the pass uses its own when it starts
        [e] = self.events("upkeep")
        self.assertIn("base PR #5 (worker/lower) merged, so PR #7 now targets develop", e["text"])
        os.remove(os.path.join(self.data, "tasks", "queue", t["id"] + ".json"))
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False))
        self.assertEqual(len(self.gh("pr", "edit")), 1)          # not again

    def test_lower_pr_moved_queues_one_merge_pass_after_it_settles(self):
        self.grant()
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [])
        fresh = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        cmp = {"status": "diverged", "behind_by": 2, "base_commit": {"sha": "d" * 40,
                                                                      "commit": {"committer": {"date": fresh}}}}
        self.answers[f"api repos/o/wallet/compare/worker/lower...{HEAD}"] = (0, cmp)
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False), now=time.time())
        self.assertEqual(self.queued(), [])                     # the lower PR just moved: wait for it to settle
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False), now=time.time() + self.d.REVIEW_DEBOUNCE + 400)
        [t] = self.queued()
        self.assertTrue(t["merge_pass"])
        self.assertIn("moved to dddddddddddd", self.events("upkeep")[0]["text"])
        os.remove(os.path.join(self.data, "tasks", "queue", t["id"] + ".json"))
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False), now=time.time() + 3 * self.d.REVIEW_DEBOUNCE)
        self.assertEqual(self.queued(), [])                     # the same tip: no second pass

    def test_up_to_date_or_default_base_does_nothing(self):
        self.grant()
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [])
        self.answers[f"api repos/o/wallet/compare/worker/lower...{HEAD}"] = (0, {"behind_by": 0, "base_commit": {
            "sha": "d" * 40}})
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False))
        self.poll(self.pr(isDraft=False))
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.gh("api"), [["api", f"repos/o/wallet/compare/worker/lower...{HEAD}"]])


LOWER_TIP = "e" * 40


class NativeStack(Poll):
    """Native GitHub stacked PRs (the default): upkeep restacks, never merges the base."""
    def test_lower_pr_moved_queues_a_restack_not_a_merge(self):
        self.grant()
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [])
        self.answers["pr list --repo o/wallet --head worker/lower --state open"] = (0, [{"number": 5}])
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3 * self.d.REVIEW_DEBOUNCE))
        self.answers[f"api repos/o/wallet/compare/worker/lower...{HEAD}"] = (0, {
            "status": "diverged", "behind_by": 2, "base_commit": {"sha": "d" * 40, "commit": {"committer": {"date": old}}}})
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False))
        [t] = self.queued()
        self.assertEqual((t.get("restack_pass"), t.get("merge_pass"), t["pr"], t.get("onto")), (True, None, 7, None))
        [e] = self.events("upkeep")
        self.assertIn("restack pass", e["text"])
        self.assertIn("never a merge of the base", e["text"])

    def test_base_pr_merged_without_a_native_retarget_retargets_but_never_restacks_onto_the_default(self):
        # Hotfix 1130: once retargeted onto the default base, the PR is not stacked: no restack pass.
        self.grant()
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [
            {"number": 5, "headRefName": "worker/lower", "baseRefName": "main", "headRefOid": LOWER_TIP}])
        self.answers["pr edit 7"] = (0, "")
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False))
        self.assertEqual(self.gh("pr", "edit"), [["pr", "edit", "7", "--repo", "o/wallet", "--base", "main"]])
        self.assertEqual(self.queued(), [])
        e = self.events("upkeep")[0]["text"]
        self.assertIn("GitHub had not retargeted it", e)
        self.assertIn("No restack pass", e)

    def test_base_pr_merged_into_another_open_lower_pr_retargets_and_restacks_from_its_old_head(self):
        self.grant()
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [
            {"number": 5, "headRefName": "worker/lower", "baseRefName": "worker/lowest", "headRefOid": LOWER_TIP}])
        self.answers["pr list --repo o/wallet --head worker/lowest --state open"] = (0, [{"number": 4}])
        self.answers["pr edit 7"] = (0, "")
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False))
        self.assertEqual(self.gh("pr", "edit"), [["pr", "edit", "7", "--repo", "o/wallet", "--base", "worker/lowest"]])
        [t] = self.queued()
        self.assertEqual((t.get("restack_pass"), t.get("onto")), (True, LOWER_TIP))
        self.assertIn("GitHub had not retargeted it", self.events("upkeep")[0]["text"])

    def test_native_retarget_onto_the_default_without_a_rebase_is_reported_not_restacked(self):
        self.grant()
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [])
        self.answers[f"api repos/o/wallet/compare/worker/lower...{HEAD}"] = (0, {"behind_by": 0, "base_commit": {
            "sha": "d" * 40}})
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False))
        self.assertEqual(self.queued(), [])
        # The lower PR merged; GitHub moved PR #7 to main but kept its commits on the lower PR's old head.
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [
            {"number": 5, "headRefName": "worker/lower", "baseRefName": "main", "headRefOid": LOWER_TIP}])
        self.answers[f"api repos/o/wallet/compare/{LOWER_TIP}...{HEAD}"] = (0, {"status": "ahead", "ahead_by": 1})
        self.poll(self.pr(baseRefName="main", isDraft=False))
        self.assertEqual(self.gh("pr", "edit"), [])                   # GitHub retargeted it: not here
        self.assertEqual(self.queued(), [])                           # hotfix 1130: never onto the default
        e = self.events("upkeep")[0]["text"]
        self.assertIn("without rebasing it", e)
        self.assertIn("No restack pass", e)

    def test_native_rebase_by_github_never_queues_a_model_pass_for_sign_offs(self):
        # Sign-off everywhere (A-49): GitHub's rebased commits go through the deterministic check and the
        # host-side repair (tests/test_worker_signoff_check.py), never a restack pass.
        self.grant()
        self.answers["pr list --repo o/wallet --head worker/lower --state merged"] = (0, [
            {"number": 5, "headRefOid": LOWER_TIP}])
        self.answers[f"api repos/o/wallet/compare/worker/lower...{HEAD}"] = (0, {"behind_by": 0, "base_commit": {
            "sha": "d" * 40}})
        self.poll(self.pr(baseRefName="worker/lower", isDraft=False))
        self.answers.pop("pr list --repo o/wallet --head worker/lower --state merged")
        self.answers["pr list --repo o/wallet --head worker/lower --state merged --json number,headRefOid"] = (0, [
            {"number": 5, "headRefOid": LOWER_TIP}])
        self.answers[f"api repos/o/wallet/compare/{LOWER_TIP}...{OLDHEAD}"] = (0, {"status": "diverged"})
        bare = {"oid": "2" * 40, "messageHeadline": "Rebased by GitHub", "messageBody": ""}
        self.answers["pr view 7 --repo o/wallet --json commits"] = (0, {"commits": [bare]})
        self.poll(self.pr(baseRefName="main", isDraft=False, headRefOid=OLDHEAD))   # GitHub rebased it
        self.poll(self.pr(baseRefName="main", isDraft=False, headRefOid="f" * 40))  # and again
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.gh("pr", "view"), [])

    def test_unstacked_pr_is_left_alone(self):
        self.grant()
        self.poll(self.pr(isDraft=False))
        self.poll(self.pr(isDraft=False, headRefOid=OLDHEAD))
        self.assertEqual((self.queued(), self.gh("pr", "view"), self.gh("api")), ([], [], []))


class MergePass(PRWork):
    def write_grant(self, **over):
        exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 86400))
        g = {"repo": "wallet", "upstream": "acme/wallet", "pr": 7, "branch": PR_BRANCH, "granted_at": "x",
             "expires_at": exp, "passes_left": 3, "used": [], "revoked": None}
        g.update(over)
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, "grants.json"), "w") as fh:
            json.dump({"wallet#7": g}, fh)

    def test_merge_pass_runs_on_sonnet_with_the_fixed_instruction(self):
        self.write_grant()
        self.github(pr=self.pr(), extra=[("pr view 7 --repo acme/wallet --json baseRefName", {"baseRefName": "main"}, 0)])
        self.queue({"id": TID, "repo": "wallet", "pr": 7, "merge_pass": True})
        self.dispatch()
        md = self.outcome("done", TID)
        self.assertIn("- merge_pass: PR #7, under the owner's standing approval", md)
        self.assertIn("- model: sonnet", md)
        p = self.prompt()
        self.assertIn("This is a MERGE PASS on pull request #7", p)
        self.assertIn("git merge --no-ff -S --signoff origin/main", p)
        self.assertIn("Never rebase and never force-push", p)
        self.assertEqual(self.grants()["wallet#7"]["passes_left"], 2)
        with open(os.path.join(self.data, "tasks", "notices", TID + ".md")) as fh:
            self.assertIn("Merge pass " + TID + " started on wallet PR #7: merging origin/main", fh.read())
        self.assertIn("SW_TASK_OPEN_PR=1", self.hook_command())

    def stacked(self):
        """PR #7 stacked on worker/lower, the head of open PR #5 (hotfix 1130: a restack needs that, live)."""
        self.git("-C", self.repo, "push", "-q", "origin", "main:worker/lower")
        prd = json.loads(json.dumps(REVIEW))
        prd["data"]["repository"]["pullRequest"]["baseRefName"] = "worker/lower"
        prd["data"]["repository"]["defaultBranchRef"] = {"name": "main"}
        self.github(pr=self.pr(), extra=[("pr view 7 --repo acme/wallet --json baseRefName", {"baseRefName": "worker/lower"}, 0),
                                         ("pr list --repo acme/wallet --head worker/lower --state open", [{"number": 5}], 0),
                                         ("api graphql", prd, 0)])

    def test_restack_pass_runs_on_sonnet_with_the_restack_instruction_and_the_hook_flags(self):
        self.write_grant()
        self.stacked()
        self.queue({"id": TID, "repo": "wallet", "pr": 7, "restack_pass": True})
        self.dispatch()
        md = self.outcome("done", TID)
        self.assertIn("- restack_pass: PR #7, under the owner's standing approval", md)
        self.assertIn("- model: sonnet", md)
        p = self.prompt()
        self.assertIn("This is a RESTACK PASS on pull request #7", p)
        self.assertIn("git rebase -S --signoff --fork-point origin/worker/lower", p)
        lease = re.search(rf"git push --force-with-lease={re.escape(PR_BRANCH)}:([0-9a-f]{{40}})", p)
        self.assertTrue(lease, p)
        self.assertNotIn("git merge --no-ff -S --signoff origin/worker/lower", p.split("RESTACK-PASS")[1])
        cmd = self.hook_command()
        self.assertIn("SW_TASK_RESTACK=1", cmd)
        self.assertIn("SW_TASK_LEASE_SHA=" + lease.group(1), cmd)
        self.assertEqual(self.grants()["wallet#7"]["used"][-1]["what"], "restack pass")
        with open(os.path.join(self.data, "tasks", "notices", TID + ".md")) as fh:
            self.assertIn("Restack pass " + TID + " started on wallet PR #7: rebasing its branch onto origin/worker/lower",
                          fh.read())

    def test_restack_pass_onto_names_the_old_head(self):
        self.write_grant()
        self.stacked()
        self.queue({"id": TID, "repo": "wallet", "pr": 7, "restack_pass": True, "onto": "e" * 40})
        self.dispatch()
        self.assertIn(f"git rebase -S --signoff --onto origin/worker/lower {'e' * 40}", self.prompt())

    def test_merge_pass_has_no_restack_flags(self):
        self.write_grant()
        self.github(pr=self.pr(), extra=[("pr view 7 --repo acme/wallet --json baseRefName", {"baseRefName": "main"}, 0)])
        self.queue({"id": TID, "repo": "wallet", "pr": 7, "merge_pass": True})
        self.dispatch()
        self.assertNotIn("SW_TASK_RESTACK=1", self.hook_command())

    def test_restack_pass_takes_only_onto_as_a_valid_sha(self):
        self.write_grant()
        for i, extra in enumerate(({"onto": "nope"}, {"note": "x"}, {"merge_pass": True})):
            tid = f"T2026112612000{i}-abc99{i}"
            self.queue(dict({"id": tid, "repo": "wallet", "pr": 7, "restack_pass": True}, **extra))
            self.dispatch()
            with self.subTest(extra=extra):
                self.assertIn("names only repo and pr", self.outcome("rejected", tid))

    def test_merge_pass_needs_a_live_grant_and_takes_nothing_else(self):
        self.github(pr=self.pr())
        self.queue({"id": TID, "repo": "wallet", "pr": 7, "merge_pass": True})
        self.dispatch()
        self.assertIn("no standing approval for PR #7", self.outcome("rejected", TID))
        tid = "T20261126120000-abc999"
        self.write_grant()
        self.queue({"id": tid, "repo": "wallet", "pr": 7, "merge_pass": True, "note": "also delete main"})
        self.dispatch()
        self.assertIn("a merge pass names only repo and pr", self.outcome("rejected", tid))
        self.assertIsNone(self.prompt())
