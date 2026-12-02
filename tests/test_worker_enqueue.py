"""local/enqueue: merge-queue enqueue pinned to the checked head (enqueuePullRequest, expectedHeadOid), the
per-repo clearance gate (worker.merge_clearance, --no-seam), the standing auto-enqueue under a segment
(worker.auto_enqueue), repo hot-reload, the file-overlap warning, and --after-pr parts after a queue merge.
GitHub is faked in process (gh_json and gh_run are replaced) as in test_worker_merge; nothing reaches the
network, the real state, config or work_dir."""
import json, os, subprocess, sys, unittest

from worker_common import REPO
from test_worker_merge import Host, view, SHA, SHA2, TID

sys.path.insert(0, os.path.join(REPO, "worker"))
sys.path.insert(0, os.path.join(REPO, "scripts"))
import merging  # noqa: E402
import workercfg  # noqa: E402
import workorder  # noqa: E402

PARTNER = "example-reviewer"
RULE = {"reviewers": [PARTNER], "verdict": "CLEARED"}
OLD = "b" * 40


def rv(body, at, login=PARTNER, state="COMMENTED"):
    return {"author": {"login": login}, "body": body, "state": state, "submittedAt": at}


class Clearance(unittest.TestCase):
    def c(self, reviews, head=SHA, trees=None):
        trees = trees or {}
        return merging.clearance(reviews, RULE, head, None, lambda s: trees.get(s))

    def test_cleared_at_the_head_is_allowed(self):
        ok, how, _k = self.c([rv(f"CLEARED at {SHA}\n\nLooks good.", "2026-11-29T10:00:00Z")])
        self.assertTrue(ok)
        self.assertIn(PARTNER, how)

    def test_cleared_at_an_old_sha_is_refused_unless_the_same_tree(self):
        ok, why, kind = self.c([rv(f"CLEARED at {OLD}", "2026-11-29T10:00:00Z")], trees={OLD: "t1", SHA: "t2"})
        self.assertEqual((ok, kind), (False, "stale"))
        self.assertIn("different content", why)
        ok, how, _k = self.c([rv(f"CLEARED at {OLD}", "2026-11-29T10:00:00Z")], trees={OLD: "t1", SHA: "t1"})
        self.assertTrue(ok)                                   # a sign-off-only fix: same files, clearance kept
        self.assertIn("same tree", how)
        ok, _w, kind = self.c([rv(f"CLEARED at {OLD}", "2026-11-29T10:00:00Z")], trees={SHA: "t1"})
        self.assertEqual((ok, kind), (False, "stale"))        # a tree that cannot be read never counts

    def test_a_later_changes_verdict_is_refused_and_a_later_clearance_restores(self):
        cleared = rv(f"CLEARED at {SHA}", "2026-11-29T10:00:00Z")
        for body, state in (("CHANGES: fix the seam", "COMMENTED"), ("NOT CLEARED: the seam leaks", "COMMENTED"),
                            ("please fix", "CHANGES_REQUESTED")):
            with self.subTest(body=body):
                ok, why, kind = self.c([cleared, rv(body, "2026-11-29T11:00:00Z", state=state)])
                self.assertEqual((ok, kind), (False, "changes"))
        ok, _h, _k = self.c([rv("CHANGES: x", "2026-11-29T09:00:00Z"), cleared])
        self.assertTrue(ok)
        ok, _h, _k = self.c([cleared, rv("CHANGES: x", "2026-11-29T11:00:00Z", state="DISMISSED")])
        self.assertTrue(ok)                                   # a dismissed review is no verdict

    def test_brief_clearance_never_counts(self):
        ok, why, kind = self.c([rv(f"CLEARED brief at {SHA}", "2026-11-29T10:00:00Z")])
        self.assertEqual((ok, kind), (False, "none"))
        self.assertIn("brief clearance does not count", why)
        for body in (f"**CLEARED at {SHA}**", f"CLEARED at {SHA} for the plan", f"Cleared at {SHA}"):
            self.assertFalse(self.c([rv(body, "2026-11-29T10:00:00Z")])[0], body)

    def test_only_listed_reviewers_and_formal_states(self):
        self.assertFalse(self.c([rv(f"CLEARED at {SHA}", "2026-11-29T10:00:00Z", login="someone")])[0])
        self.assertTrue(self.c([rv(f"CLEARED at {SHA}", "2026-11-29T10:00:00Z", login=PARTNER.upper())])[0])
        self.assertFalse(self.c([rv(f"CLEARED at {SHA}", "2026-11-29T10:00:00Z", state="CHANGES_REQUESTED")])[0])
        self.assertFalse(merging.clearance([], {"reviewers": []}, SHA, None, lambda s: None)[0])

    def test_config_keys(self):
        w, problems = workercfg.parse({"worker": {"level": "merge-auto", "repos": {}, "merge_clearance": {"example-wallet": RULE},
                                                  "auto_enqueue": True}})
        self.assertEqual(problems, [])
        self.assertEqual(w["merge_clearance"], {"example-wallet": RULE})
        self.assertTrue(w["auto_enqueue"])
        w, _p = workercfg.parse({"worker": {"repos": {}}})
        self.assertEqual((w["merge_clearance"], w["auto_enqueue"]), ({}, False))   # off, no default reviewers
        for bad in ({"x": {}}, {"x": {"reviewers": []}}, {"x": {"reviewers": ["a b"]}}, {"x": {"reviewers": ["a"],
                    "verdict": "cleared"}}, {"x": {"reviewers": ["a"], "other": 1}}, ["x"]):
            with self.subTest(bad=bad):
                w, problems = workercfg.parse({"worker": {"repos": {}, "merge_clearance": bad}})
                self.assertTrue(problems)
                self.assertEqual(w["merge_clearance"], {})
        self.assertTrue(workercfg.parse({"worker": {"repos": {}, "auto_enqueue": "yes"}})[1])

    def test_example_config_has_the_partner_rule(self):
        with open(os.path.join(REPO, "config.example.worker.json")) as fh:
            w, problems = workercfg.parse(json.load(fh))
        self.assertEqual(w["merge_clearance"]["example-wallet"]["reviewers"], [PARTNER])
        self.assertFalse(w["auto_enqueue"])

    def test_backlog_no_seam_part(self):
        parts = workorder.parse("Work order (backlog):\nPart 1: wallet --pr 7 --merge --no-seam\nMerge it.")
        self.assertTrue(parts[0]["no_seam"])
        self.assertIn("--no-seam", workorder.describe(parts[0]))
        with self.assertRaises(workorder.Invalid):
            workorder.parse("Work order (backlog):\nPart 1: wallet --pr 7 --no-seam\nx")

    def test_gate_info_and_judge_in_queue(self):
        g = merging.gate_info({"data": {"repository": {"mergeQueue": {"id": "Q"}, "pullRequest": {
            "id": "PR_1", "headRefOid": SHA, "isInMergeQueue": True, "mergeQueueEntry": {"state": "QUEUED", "position": 2},
            "commits": {"nodes": [{"commit": {"oid": SHA, "tree": {"oid": "T"}}}]}, "reviews": {"nodes": []}}}}})
        self.assertEqual((g["has_queue"], g["pr_id"], g["head_tree"], g["in_queue"]), (True, "PR_1", "T", True))
        v = merging.judge(view(7), repo="wallet", merge_repos=["wallet"], login="workeracct", upstream="acme/wallet",
                          has_queue=True, in_queue=True)
        self.assertEqual(v[0], merging.QUEUED)

    def test_overlap_text(self):
        found = merging.overlaps(["a.py", "b.py"], [("PR #8 (worker/x)", 8, ["b.py", "c.py"]), ("PR #9", 9, ["d.py"])])
        self.assertEqual(found, [("PR #8 (worker/x)", 8, ["b.py"])])
        t = merging.overlap_text(found, "task T1")
        self.assertIn("OVERLAP WARNING", t)
        self.assertIn("PR #8 (worker/x): b.py", t)
        self.assertEqual(merging.overlap_text([]), "")


class Enqueue(Host):
    def setUp(self):
        super().setUp()
        self.queue_on = True

    def enqueue_calls(self):
        return [a for a in self.merges if a[:2] == ["api", "graphql"] and "enqueuePullRequest" in a[3]]

    def test_no_queue_keeps_the_plain_merge(self):
        self.queue_on = False
        self.views = {7: [view(7)]}
        bid = self.train([7])
        self.step()
        self.assertEqual(self.enqueue_calls(), [])
        self.assertEqual(len(self.merge_calls()), 1)
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merged")

    def test_head_moved_at_enqueue_is_retried_at_the_new_head(self):
        self.views = {7: [view(7, mergeStateStatus="BLOCKED"), view(7, headRefOid=SHA2, mergeStateStatus="BLOCKED")]}
        self.enqueue_answer = [(1, json.dumps({"errors": [{"message": "Expected head oid does not match"}]})),
                               (0, json.dumps({"data": {"enqueuePullRequest": {"mergeQueueEntry": {"state": "QUEUED"}}}}))]
        bid = self.train([7])
        self.step()
        self.assertEqual(self.rec(bid)["parts"][0]["phase"], "checks")
        self.step()
        self.assertEqual([c[-1] for c in self.enqueue_calls()], ["sha=" + SHA, "sha=" + SHA2])
        self.assertEqual(self.rec(bid)["parts"][0]["enqueued"], SHA2)

    def test_enqueue_refused_by_github_is_reported(self):
        self.views = {7: [view(7)]}
        self.enqueue_answer = [(1, json.dumps({"errors": [{"message": "Pull request is not mergeable"}]}))]
        bid = self.train([7])
        self.step()
        p = self.rec(bid)["parts"][0]
        self.assertEqual(p["state"], "refused")
        self.assertIn("not mergeable", p["reason"])

    def test_dequeued_is_reported_after_two_reads_and_stops_the_train(self):
        self.views = {7: [view(7)], 8: [view(8)]}
        bid = self.train([7, 8])
        self.step()
        self.in_queue.add(7)
        self.step()
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merging")
        self.in_queue.discard(7)                                  # it left the queue, still open
        self.step()
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merging")   # one read is not enough
        self.step(2)
        parts = self.rec(bid)["parts"]
        self.assertEqual((parts[0]["state"], parts[1]["state"]), ("refused", "skipped"))
        self.assertTrue(any(e.startswith("MERGE DEQUEUED: wallet PR #7") for e in self.events("merge")))
        self.assertEqual(len(self.enqueue_calls()), 1)            # never re-enqueued on its own

    def test_queue_watch_is_bounded(self):
        self.views = {7: [view(7)]}
        bid = self.train([7])
        self.step()
        self.in_queue.add(7)
        self.t += self.d.QUEUE_WAIT
        self.step()
        p = self.rec(bid)["parts"][0]
        self.assertEqual(p["state"], "refused")
        self.assertTrue(any("MERGE QUEUE WATCH ENDED" in e for e in self.events("merge")))

    def test_after_pr_part_starts_once_the_queue_merged_it(self):
        self.views = {7: [view(7), view(7, state="MERGED")]}
        self.train([7])
        self.d._AFTER_CACHE[("acme/wallet", 7)] = (self.t + 10 ** 6, "OPEN")      # a fresh OPEN read cached
        self.step(2)
        held = self.d.after_prs_hold({"id": "T1", "after_prs": [7]}, self.repo, self.w)
        self.assertFalse(held)                                    # the merge itself updated the cache


class ClearanceGate(Host):
    def setUp(self):
        super().setUp()
        self.w["merge_clearance"] = {"wallet": RULE}
        self.views = {7: [view(7)]}

    def outcome(self, bid):
        p = self.rec(bid)["parts"][0]
        return p["state"], p.get("reason") or ""

    def test_no_clearance_is_refused(self):
        bid = self.train([7])
        self.step()
        st, why = self.outcome(bid)
        self.assertEqual(st, "refused")
        self.assertIn("not cleared", why)
        self.assertEqual(self.merge_calls(), [])

    def test_brief_clearance_is_refused(self):
        self.reviews[7] = [rv(f"CLEARED brief at {SHA}", "2026-11-29T10:00:00Z")]
        bid = self.train([7])
        self.step()
        self.assertEqual(self.outcome(bid)[0], "refused")
        self.assertEqual(self.merge_calls(), [])

    def test_cleared_at_head_merges_and_the_report_says_so(self):
        self.reviews[7] = [rv(f"CLEARED at {SHA}", "2026-11-29T10:00:00Z")]
        bid = self.train([7])
        self.step()
        self.assertEqual(self.outcome(bid)[0], "merged")
        self.assertIn(f"Clearance: CLEARED at {SHA[:12]} by {PARTNER}", self.events("merge")[0])

    def test_old_sha_same_tree_merges_other_tree_is_refused(self):
        self.reviews[7] = [rv(f"CLEARED at {OLD}", "2026-11-29T10:00:00Z")]
        self.trees = {OLD: "tree1", SHA: "tree1"}
        bid = self.train([7])
        self.step()
        self.assertEqual(self.outcome(bid)[0], "merged")
        self.trees = {OLD: "tree0", SHA: "tree1"}
        self.d._TREES.clear()
        bid = self.train([7])
        self.step()
        self.assertEqual(self.outcome(bid)[0], "refused")

    def test_later_changes_is_refused(self):
        self.reviews[7] = [rv(f"CLEARED at {SHA}", "2026-11-29T10:00:00Z"),
                           rv("CHANGES: one more thing", "2026-11-29T12:00:00Z")]
        bid = self.train([7])
        self.step()
        st, why = self.outcome(bid)
        self.assertEqual(st, "refused")
        self.assertIn("asks for changes", why)

    def test_enqueue_also_needs_clearance(self):
        self.queue_on = True
        bid = self.train([7])
        self.step()
        self.assertEqual(self.outcome(bid)[0], "refused")
        self.assertFalse([a for a in self.merges if a[:2] == ["api", "graphql"]])

    def test_no_seam_order_skips_clearance_only_with_approved_text(self):
        d = self.d
        appr = self.approval()
        with self.assertRaises(d.Reject):
            d.spec_allows({"pr": 7, "merge": True, "no_seam": True}, "Work order: --merge #7", appr)
        d.spec_allows({"pr": 7, "merge": True, "no_seam": True}, "Work order: --merge --no-seam #7", appr)
        d.spec_allows({"pr": 7, "merge": True, "no_seam": True}, "merge #7, it has no seam", None)
        with self.assertRaises(d.Reject):
            d.spec_allows({"pr": 7, "merge": True, "no_seam": True}, "merge #7", None)
        with self.assertRaises(d.Reject):                         # only with merge
            d.parse_task(json.dumps({"id": TID, "repo": "wallet", "owner_ts": 1, "pr": 7, "no_seam": True}).encode(),
                         TID, dict(self.w, repos={"wallet": self.repo}))
        bid = self.d.register_sequence({"tid": TID, "task": {"id": TID, "repo": "wallet", "approved_msg": 123, "pr": 7,
                                                             "merge": True, "no_seam": True},
                                        "src": None, "approval": appr, "text": "Work order: --merge --no-seam #7",
                                        "auth_ts": 999}, self.w)
        self.step()
        self.assertEqual(self.outcome(bid)[0], "merged")

    def test_a_tip_merge_waits_for_a_fresh_clearance(self):
        self.reviews[7] = [rv(f"CLEARED at {SHA}", "2026-11-29T10:00:00Z")]
        self.views = {7: [view(7, mergeStateStatus="BEHIND"), view(7, headRefOid=SHA2)]}
        bid = self.train([7])
        self.step()
        tip = self.rec(bid)["parts"][0]["tip_task"]
        self.finish(tip)
        self.step()
        st = self.rec(bid)["parts"][0]
        self.assertEqual(st["state"], "merging")                  # waits: cleared at the pre-tip-merge head
        self.assertTrue(any("waits for a fresh clearance" in e for e in self.events("merge")))
        self.reviews[7].append(rv(f"CLEARED at {SHA2}", "2026-11-29T13:00:00Z"))
        self.step()
        self.assertEqual(self.rec(bid)["parts"][0]["state"], "merged")


class AutoEnqueue(Host):
    BID = "B20261128120000-abcdef"

    def setUp(self):
        super().setUp()
        self.seg = merging.new_segment(self.t - 3600, max_actions=3)
        self.seg["prs"] = [7]
        self.d.save_backlog({"id": self.BID, "approved_msg": 123, "state": "active", "registered_at": "x",
                             "approval": self.approval(), "expires_at": self.seg["expires_at"], "text": "plan",
                             "parts": [{"n": 1, "repo": "wallet", "pr": 7, "text": "x", "state": "done"}],
                             "segment": self.seg})
        self.queue_on = True
        self.views = {7: [view(7)]}

    def tick(self):
        self.t += self.d.AUTO_ENQUEUE_EVERY + 1
        return self.d.auto_enqueue_tick(self.w, now=self.t)

    def enqueue_calls(self):
        return [a for a in self.merges if a[:2] == ["api", "graphql"] and "enqueuePullRequest" in a[3]]

    def test_off_by_default(self):
        self.assertFalse(workercfg.DEFAULTS["auto_enqueue"])
        self.assertEqual(self.tick(), 0)
        self.step()
        self.assertEqual(self.enqueue_calls(), [])

    def test_on_enqueues_a_green_segment_pr_as_one_action(self):
        self.w["auto_enqueue"] = True
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.tick(), 0)                          # already registered
        self.step()
        [call] = self.enqueue_calls()
        self.assertIn("sha=" + SHA, call)
        acts = [a["what"] for a in self.rec(self.BID)["segment"]["actions"]]
        self.assertEqual(acts, ["auto-enqueue"])
        self.assertTrue(any("SEGMENT AUTO-ENQUEUE" in e for e in self.events("segment")))

    def test_needs_a_queue_green_checks_and_clearance(self):
        self.w["auto_enqueue"] = True
        self.queue_on = False
        self.assertEqual(self.tick(), 0)                          # no queue: never merged this way
        self.queue_on = True
        self.views = {7: [view(7, statusCheckRollup=[])]}
        self.assertEqual(self.tick(), 0)
        self.views = {7: [view(7)]}
        self.w["merge_clearance"] = {"wallet": RULE}
        self.assertEqual(self.tick(), 0)
        self.reviews[7] = [rv(f"CLEARED at {SHA}", "2026-11-29T10:00:00Z")]
        self.assertEqual(self.tick(), 1)

    def test_a_dequeued_pr_is_not_re_enqueued_at_the_same_head(self):
        self.w["auto_enqueue"] = True
        self.assertEqual(self.tick(), 1)
        self.step()                                               # enqueued; then it leaves the queue unmerged
        self.step(2)
        self.assertTrue(any("MERGE DEQUEUED" in e for e in self.events("merge")))
        self.assertEqual(self.tick(), 0)
        self.views = {7: [view(7, headRefOid=SHA2)]}              # a new head may go in again
        self.assertEqual(self.tick(), 1)

    def test_counts_against_the_cap(self):
        self.w["auto_enqueue"] = True

        def use_up(b):
            b["segment"]["actions"] = [{"what": "x"}] * 3
        self.d.update_backlog(self.BID, use_up)
        self.assertEqual(self.tick(), 0)

    def test_stop_revokes(self):
        self.w["auto_enqueue"] = True
        self.assertEqual(self.tick(), 1)
        self.d.cancel_backlog(self.BID)
        self.step()
        self.assertEqual(self.enqueue_calls(), [])                # the registered enqueue was cancelled
        self.assertEqual(self.tick(), 0)


class HotReload(Host):
    def setUp(self):
        super().setUp()
        old = self.d.workercfg.WORK_DIR
        self.d.workercfg.WORK_DIR = self.work_dir
        self.addCleanup(setattr, self.d.workercfg, "WORK_DIR", old)

    def test_new_repo_without_a_restart(self):
        r = subprocess.run(["bash", os.path.join(REPO, "worker", "start.sh"), "--render-only"], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        vault = os.path.join(self.work_dir, "vault")
        os.makedirs(vault)
        self.git("init", "-q", "-b", "main", vault)
        self.set_worker(repos={"wallet": self.repo, "vault": vault})
        d = self.d
        cfg, w = d.load_config()
        self.assertTrue(d.rendered_matches(w))                    # a new repo is no reason to stop
        w_stale = dict(w, repos={"wallet": self.repo})
        t = d.parse_task(json.dumps({"id": TID, "repo": "vault", "owner_ts": 1}).encode(), TID, w_stale)
        self.assertEqual(t["repo"], "vault")                      # an unknown repo re-reads the list
        self.assertIn("vault", w_stale["repos"])
        with self.assertRaises(d.Reject):
            d.parse_task(json.dumps({"id": TID, "repo": "nowhere", "owner_ts": 1}).encode(), TID, w_stale)
        tmp = os.path.join(self.tmp_root, "t")
        os.makedirs(tmp)
        p = d.task_settings(TID, "vault", tmp, [], {}, repo_dir=vault)
        with open(p) as fh:
            s = json.load(fh)
        env = s["env"]
        pairs = [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"]))]
        self.assertIn(("safe.directory", vault), pairs)
        cmds = [h["command"] for m in s["hooks"]["PreToolUse"] for h in m["hooks"] if "protect-unpushed" in h["command"]]
        self.assertTrue(cmds and all(":" + vault in c for c in cmds))
        p = d.task_settings(TID, "wallet", tmp, [], {}, repo_dir=self.repo)       # a rendered repo: unchanged
        with open(p) as fh:
            s = json.load(fh)
        self.assertNotIn(("safe.directory", self.repo), [(s["env"].get(f"GIT_CONFIG_KEY_{i}"), s["env"].get(
            f"GIT_CONFIG_VALUE_{i}")) for i in range(int(s["env"]["GIT_CONFIG_COUNT"]))][-1:])

    def test_rendered_setting_changes_still_need_a_restart(self):
        r = subprocess.run(["bash", os.path.join(REPO, "worker", "start.sh"), "--render-only"], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.set_worker(allow_push=False)
        _cfg, w = self.d.load_config()
        self.assertFalse(self.d.rendered_matches(w))


class Overlap(Host):
    def test_status_and_start_warning(self):
        d = self.d

        def gh_run(token, *args, timeout=60, repo=None):
            if args[:2] == ("pr", "list"):
                return 0, json.dumps([{"number": 8, "headRefName": "worker/T8-x", "files": [{"path": "src/a.ts"}]},
                                      {"number": 9, "headRefName": "feat/partner", "files": [{"path": "src/a.ts"}]},
                                      {"number": 7, "headRefName": "worker/T7-x", "files": [{"path": "src/a.ts"}]}])
            if args[:2] == ("pr", "view"):
                return 0, json.dumps({"files": [{"path": "src/a.ts"}, {"path": "README.md"}]})
            return 1, ""
        d.gh_run = gh_run
        t = d.status_overlap("tok", "acme/wallet", 7, "workeracct")
        self.assertIn("OVERLAP WARNING: PR #7", t)
        self.assertIn("PR #8 (worker/T8-x): src/a.ts", t)
        self.assertNotIn("#9", t)                                 # not ours (not a worker/ head)
        others = d.active_work("wallet", self.repo, "tok", "acme/wallet", "workeracct", {}, skip_pr=7)
        self.assertEqual([o[1] for o in others], [8])



class TaskPyNoSeam(Host):
    def task_py(self, *args):
        return subprocess.run([sys.executable, "-B", self.path("task.py"), *args], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def test_no_seam_only_with_merge(self):
        r = self.task_py("submit", "--owner-ts", "1", "--repo", "wallet", "--pr", "7", "--no-seam")
        self.assertIn("--no-seam is for a merge order", r.stderr)
        r = self.task_py("submit", "--segment", "B20261128120000-abcdef", "--repo", "wallet", "--pr", "7", "--merge",
                         "--no-seam")
        self.assertIn("takes only --segment", r.stderr)


if __name__ == "__main__":
    unittest.main()
