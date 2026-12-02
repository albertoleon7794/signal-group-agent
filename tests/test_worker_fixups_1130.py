"""Harness 1130 fix-ups: B6 typed host fix-ups (D1, D2, D15; report item 7), the secret-scan allowlist (item 9),
the single-order follow-up grant (item 10), the claims format header (item 16), the second watch's replay
(item 17) and the batch status (item 18). GitHub is faked in process; git runs on throwaway repos."""
import json, os, subprocess, sys, time, unittest

from worker_common import REPO
from test_worker_merge import Host, view, SHA, SHA2

sys.path.insert(0, os.path.join(REPO, "scripts"))
sys.path.insert(0, os.path.join(REPO, "worker"))
sys.path.insert(0, os.path.join(REPO, "worker", "hooks"))
import claims  # noqa: E402
import fixupspec  # noqa: E402
import fixups  # noqa: E402
import merging  # noqa: E402
import prwork  # noqa: E402
import secretscan  # noqa: E402
import singlegrant  # noqa: E402
import statusbatch  # noqa: E402
import workercfg  # noqa: E402

TID = "T20261130100000-abc123"
TEST_RULE = {"name": "test-keys", "paths": ["**/__tests__/**", "**/*.test.ts"],
             "pattern": r"\b(test|fixture|mock|fake)[A-Za-z0-9_]*(Key|Seed|Secret)\b", "why": "per-run test keys"}
KEYLINE = 'const testPrivateKey = "3fA9kLm2Qx8ZpR7tYv4WcN1bHs6Ud0Ej"'


class Spec(unittest.TestCase):
    def test_each_verb_validates_its_own_arguments_only(self):
        ok = fixupspec.validate({"verb": "enqueue", "repo": "wallet", "pr": 1130, "head": SHA})
        self.assertEqual(fixupspec.canonical(ok), f"FIX-UP enqueue --repo wallet --pr 1130 --head {SHA}")
        sp = fixupspec.validate({"verb": "scratch-prune", "repo": "wallet", "task": TID, "glob": "T2026*.log"})
        self.assertEqual(sp["older_than_days"], fixupspec.DAYS_DEFAULT)
        bad = [{"verb": "enqueue", "repo": "wallet", "pr": 1}, {"verb": "enqueue", "repo": "wallet", "pr": 1, "head": "abc"},
               {"verb": "message-fix", "repo": "wallet", "pr": 1, "task": TID},
               {"verb": "stash-drop", "repo": "wallet", "task": TID, "stash": "HEAD"},
               {"verb": "scratch-prune", "repo": "wallet", "task": TID, "glob": "**"},
               {"verb": "scratch-prune", "repo": "wallet", "task": TID, "glob": "../x*"},
               {"verb": "scratch-prune", "repo": "wallet", "task": TID, "glob": "a b"},
               {"verb": "merge-abort", "repo": "wallet", "task": "T1"},
               {"verb": "sh", "repo": "wallet"}, {"verb": "message-fix", "repo": "w; rm -rf /", "pr": 1}]
        for b in bad:
            with self.assertRaises(ValueError, msg=b):
                fixupspec.validate(b)

    def test_no_ci_rerun_fixup(self):
        with self.assertRaisesRegex(ValueError, "D15"):
            fixupspec.validate({"verb": "rerun", "repo": "wallet", "pr": 1})

    def test_the_approved_line_matches_whole_words_only(self):
        s = fixupspec.validate({"verb": "message-fix", "repo": "wallet", "pr": 1})
        self.assertTrue(fixupspec.text_has("Please 👍:\n`FIX-UP message-fix --repo wallet --pr 1`\nthanks", s))
        self.assertFalse(fixupspec.text_has("FIX-UP message-fix --repo wallet --pr 12", s))
        self.assertFalse(fixupspec.text_has("FIX-UP message-fix --repo wallet", s))


class Fixups(Host):
    """worker/fixups.py against the in-process dispatcher (GitHub faked, git real)."""

    def setUp(self):
        super().setUp()
        d = self.d
        old = d.workercfg.WORK_DIR                        # worktrees go under the fixture's work_dir, never the real one
        d.workercfg.WORK_DIR = self.work_dir
        self.addCleanup(setattr, d.workercfg, "WORK_DIR", old)
        self.assertTrue(d.worktrees_root().startswith(self.work_dir))
        self.w.update(owner_login="example-owner")
        self.cfg = {}
        self.approved = {}                            # ts -> text
        self.used = []

        def approved_message(ts, cfg, w):
            if ts not in self.approved:
                raise d.Reject("no 👍 on that message")
            return {"text": self.approved[ts], "approval_ts": ts + 1}
        d.approved_message = approved_message
        d.ledger_add = lambda ats, key, ts: self.used.append((ats, key, ts))
        self.events = []
        d.write_event = lambda kind, text: self.events.append((kind, text))

    def run_req(self, req, active=None):
        o = dict(req)
        sp = fixupspec.validate({k: v for k, v in o.items() if k not in ("approved_msg", "grant")})
        o.update(sp)
        try:
            return fixups.run_one(self.d, self.cfg, self.w, active or {}, "X20261130100000-aaaaaa", o)
        except fixups.Refused as e:
            return f"refused: {e}"

    def approve(self, req, ts=500):
        sp = fixupspec.validate(req)
        self.approved[ts] = f"Fix-up for the owner.\n{fixupspec.canonical(sp)}\n"
        return dict(req, approved_msg=ts)

    # ---- authority
    def test_no_authority_or_wrong_message_is_refused(self):
        req = {"verb": "merge-abort", "repo": "wallet", "task": TID}
        self.assertIn("no authority", self.run_req(req))
        self.assertIn("runs only after the owner's 👍", self.run_req(dict(req, grant=True)))
        self.approved[600] = "FIX-UP merge-abort --repo wallet --task T20261130100000-ffffff"
        self.assertIn("does not carry the line", self.run_req(dict(req, approved_msg=600)))
        self.assertEqual(self.used, [])

    # ---- enqueue (D2)
    def enq(self, **over):
        v = view(1130, author={"login": "example-owner"}, headRefName="feat/x", title="t", body="b")
        v.update(over)
        self.views[1130] = [v]
        self.queue_on = True
        return self.run_req(self.approve({"verb": "enqueue", "repo": "wallet", "pr": 1130, "head": SHA}))

    def test_enqueue_owner_pr_at_exact_sha(self):
        out = self.enq()
        self.assertIn("enqueued into main's merge queue at exactly", out)
        call = [c for c in self.merges if c[:2] == ["api", "graphql"]][0]
        self.assertIn("sha=" + SHA, call)
        self.assertEqual(self.used[0][1], "fixup:X20261130100000-aaaaaa")
        self.assertTrue(any(k == "fixup" for k, _t in self.events))

    def test_owner_login_has_no_personal_default(self):
        self.assertEqual(self.d.workercfg.DEFAULTS["owner_login"], "")
        with open(os.path.join(os.path.dirname(__file__), "..", "config.example.worker.json")) as fh:
            self.assertEqual(json.load(fh)["worker"]["owner_login"], "")

    def test_enqueue_refuses_while_owner_login_is_unset(self):
        for unset in ("", None):
            self.w.update(owner_login=unset)
            out = self.enq()
            self.assertIn("worker.owner_login is not set", out)
            self.assertTrue(out.startswith("refused:"))
            self.assertEqual(self.used, [])

    def test_enqueue_refusals(self):
        self.assertIn("not example-owner", self.enq(author={"login": "someone"}))
        self.assertIn("is a worker/ PR", self.enq(headRefName="worker/T1-x"))
        self.assertIn("the 👍 was for that exact sha", self.enq(headRefOid=SHA2))
        self.assertIn("checks are failed", self.enq(statusCheckRollup=[{"name": "ci", "status": "COMPLETED",
                                                                        "conclusion": "FAILURE"}]))
        self.assertIn("header word", self.enq(body="committer x\n"))
        self.queue_on = False
        self.views[1130] = [view(1130, author={"login": "example-owner"}, headRefName="feat/x", title="t", body="b")]
        self.assertIn("no merge queue", self.run_req(self.approve({"verb": "enqueue", "repo": "wallet", "pr": 1130,
                                                                    "head": SHA}, ts=700)))
        self.assertFalse([c for c in self.merges if c[:2] == ["api", "graphql"]])
        self.w["merge_repos"] = []
        self.assertIn("not on worker.merge_repos", self.enq())

    def test_enqueue_needs_clearance_where_configured(self):
        self.w["merge_clearance"] = {"wallet": {"reviewers": ["partner"], "verdict": "CLEARED"}}
        self.assertIn("not cleared", self.enq())

    # ---- message fix (B2 repair, B3 sync)
    def test_message_fix_under_grant_spends_one_action(self):
        d, spent, fixed = self.d, [], []
        ctx = {"head": SHA, "res": {"own_bad": [("x", "bad")], "own_ok": [], "skipped": [], "foreign": [], "message": ["x"]}}
        d.signoff_inspect = lambda path, token, up, pr: ctx
        d.signoff_fix = lambda repo, c, me, where: fixed.append(where) or SHA2
        d.spend = lambda repo, pr, what: spent.append(what) or {}
        with open(d.GRANTS, "w") as fh:
            json.dump({prwork.grant_key("wallet", 7): {"repo": "wallet", "pr": 7, "expires_at": "2999-01-01T00:00:00Z",
                                                       "passes_left": 2, "revoked": None}}, fh)
        out = self.run_req({"verb": "message-fix", "repo": "wallet", "pr": 7, "grant": True})
        self.assertIn("repaired", out)
        self.assertEqual(spent, ["message fix (fix-up)"])
        ctx["res"] = {"own_bad": [], "own_ok": [], "skipped": [], "foreign": [], "message": []}
        self.assertIn("nothing to fix", self.run_req({"verb": "message-fix", "repo": "wallet", "pr": 7, "grant": True}))
        self.assertIn("no standing approval", self.run_req({"verb": "message-fix", "repo": "wallet", "pr": 8,
                                                            "grant": True}))

    # ---- kept worktrees
    def kept(self, tid=TID, finished=True):
        wt = self.d.worktree_path("wallet", tid)
        os.makedirs(os.path.dirname(wt), exist_ok=True)
        self.git("-C", self.repo, "worktree", "add", "-q", "-b", f"worker/{tid}-x", wt)
        if finished:
            dd = os.path.join(self.data, "tasks", "done")
            os.makedirs(dd, exist_ok=True)
            with open(os.path.join(dd, tid + ".md"), "w") as fh:
                fh.write(f"# Task {tid}: done\n\n- status: done\n")
        return wt

    def test_merge_abort_in_a_kept_worktree(self):
        wt = self.kept()
        with open(os.path.join(self.repo, "README.md"), "w") as fh:
            fh.write("main side\n")
        self.git("-C", self.repo, "commit", "-qam", "main")
        with open(os.path.join(wt, "README.md"), "w") as fh:
            fh.write("branch side\n")
        self.git("-C", wt, "commit", "-qam", "branch")
        self.git("-C", wt, "merge", "main", check=False)
        self.assertTrue(self.git("-C", wt, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False))
        req = self.approve({"verb": "merge-abort", "repo": "wallet", "task": TID})
        self.assertIn("refused: task", self.run_req(req, active={TID: {"worktree": wt}}))
        self.assertEqual(self.used, [])                # a refusal leaves the 👍 unused
        out = self.run_req(req)
        self.assertIn("aborted the merge", out)
        self.assertEqual(len(self.used), 1)
        self.assertFalse(self.git("-C", wt, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False))
        self.assertIn("nothing to abort", self.run_req(self.approve({"verb": "merge-abort", "repo": "wallet",
                                                                     "task": TID}, ts=502)))

    def test_unfinished_or_missing_worktree_is_refused(self):
        self.kept(finished=False)
        self.assertIn("has not finished", self.run_req(self.approve({"verb": "merge-abort", "repo": "wallet", "task": TID})))
        other = "T20261130100001-fedcba"
        dd = os.path.join(self.data, "tasks", "done")
        os.makedirs(dd, exist_ok=True)
        with open(os.path.join(dd, other + ".md"), "w") as fh:
            fh.write("- status: done\n")
        self.assertIn("no kept worktree", self.run_req(self.approve({"verb": "merge-abort", "repo": "wallet",
                                                                     "task": other}, ts=503)))

    def test_stash_drop_only_on_the_tasks_branch(self):
        wt = self.kept()
        with open(os.path.join(wt, "README.md"), "a") as fh:
            fh.write("wip\n")
        self.git("-C", wt, "stash", "push", "-q", "-m", "mine")
        mine = self.git("-C", wt, "rev-parse", "stash@{0}")
        with open(os.path.join(self.repo, "README.md"), "a") as fh:
            fh.write("owner wip\n")
        self.git("-C", self.repo, "stash", "push", "-q", "-m", "his")
        his = self.git("-C", self.repo, "rev-parse", "stash@{0}")
        out = self.run_req(self.approve({"verb": "stash-drop", "repo": "wallet", "task": TID, "stash": his}))
        self.assertIn("was made on main", out)
        out = self.run_req(self.approve({"verb": "stash-drop", "repo": "wallet", "task": TID, "stash": mine}, ts=504))
        self.assertIn("dropped stash", out)
        left = self.git("-C", self.repo, "stash", "list", "--format=%H")
        self.assertEqual(left.split(), [his])
        self.assertIn("no stash entry", self.run_req(self.approve({"verb": "stash-drop", "repo": "wallet", "task": TID,
                                                                   "stash": "f" * 40}, ts=505)))

    def test_scratch_prune_removes_old_untracked_matches_only(self):
        wt = self.kept()
        old = time.time() - 9 * 86400
        for name, age in (("T2026a.log", old), ("T2026b.log", time.time()), ("keep.log", old)):
            p = os.path.join(wt, name)
            with open(p, "w") as fh:
                fh.write("x\n")
            os.utime(p, (age, age))
        os.makedirs(os.path.join(wt, "sub"))
        with open(os.path.join(wt, "T2026c.log"), "w"):
            pass
        os.utime(os.path.join(wt, "T2026c.log"), (old, old))
        self.git("-C", wt, "add", "T2026c.log")
        self.git("-C", wt, "commit", "-qm", "tracked")
        out = self.run_req(self.approve({"verb": "scratch-prune", "repo": "wallet", "task": TID, "glob": "T2026*.log"}))
        self.assertIn("removed 1 untracked file(s)", out)
        self.assertIn("1 newer one(s) kept", out)
        self.assertFalse(os.path.exists(os.path.join(wt, "T2026a.log")))
        for keep in ("T2026b.log", "keep.log", "T2026c.log", "README.md"):
            self.assertTrue(os.path.exists(os.path.join(wt, keep)), keep)

    def test_tick_answers_and_drops_stale_requests(self):
        d = self.d
        q = os.path.join(d.TASKS, fixups.REQ_DIR)
        os.makedirs(q)
        for rid, age in (("X20261130100000-aaaaaa", 0), ("X20261130100001-fedcba", 3600)):
            p = os.path.join(q, rid + ".json")
            with open(p, "w") as fh:
                json.dump({"verb": "rerun", "repo": "wallet", "pr": 1, "id": rid}, fh)
            os.utime(p, (time.time() - age, time.time() - age))
        self.assertEqual(fixups.tick(d, self.cfg, self.w, {}), 1)
        out = os.path.join(d.TASKS, fixups.OUT_DIR)
        with open(os.path.join(out, "X20261130100000-aaaaaa.txt")) as fh:
            self.assertIn("D15", fh.read())
        with open(os.path.join(out, "X20261130100001-fedcba.txt")) as fh:
            self.assertIn("dropped", fh.read())
        self.assertEqual(os.listdir(q), [])


class TaskPyFixup(Host):
    def tp(self, *args):
        return subprocess.run([sys.executable, "-B", self.path("task.py"), *args], env=self.env, capture_output=True,
                              text=True, timeout=30)

    def test_line_and_refusals(self):
        r = self.tp("fixup", "merge-abort", "--repo", "wallet", "--task", TID, "--line")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"FIX-UP merge-abort --repo wallet --task {TID}", r.stdout)
        r = self.tp("fixup", "rerun", "--repo", "wallet", "--pr", "1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("D15", r.stderr)
        r = self.tp("fixup", "merge-abort", "--repo", "wallet", "--task", TID, "--grant")
        self.assertIn("only after the owner's 👍", r.stderr)
        r = self.tp("fixup", "merge-abort", "--repo", "wallet", "--task", TID)
        self.assertIn("--approved-msg", r.stderr)
        self.assertFalse(os.path.isdir(os.path.join(self.data, "tasks", "fixup-requests")))

    def test_grant_request_is_queued(self):
        r = self.tp("fixup", "message-fix", "--repo", "wallet", "--pr", "7", "--grant", "--wait", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        q = os.path.join(self.data, "tasks", "fixup-requests")
        (name,) = os.listdir(q)
        with open(os.path.join(q, name)) as fh:
            o = json.load(fh)
        self.assertEqual((o["verb"], o["pr"], o["grant"]), ("message-fix", 7, True))
        self.assertNotIn("approved_msg", o)


class SecretAllowlist(unittest.TestCase):
    def patch(self, path, line):
        return f"commit {'a' * 40}\ndiff --git a/{path} b/{path}\n+++ b/{path}\n@@ -0,0 +1,2 @@\n+// x\n+{line}\n"

    def test_reviewed_rule_allows_a_test_key_on_a_test_path_only(self):
        rules = secretscan.compile_rules([TEST_RULE])
        allowed = []
        self.assertEqual(secretscan.scan_patch(self.patch("src/__tests__/k.test.ts", KEYLINE), rules, allowed), [])
        self.assertEqual(allowed[0][1], "test-keys")
        out = secretscan.scan_patch(self.patch("src/keys.ts", KEYLINE), rules, [])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0][2], 2)                # the exact line
        text = secretscan.describe(out)
        self.assertIn("src/keys.ts:2", text)
        self.assertIn("rule assign-entropy", text)
        self.assertIn("no allowlist rule covers this path", secretscan.allow_hints(rules, out, [TEST_RULE])[0])

    def test_line_outside_the_pattern_and_token_shapes_still_block(self):
        rules = secretscan.compile_rules([TEST_RULE])
        line = 'const signingSecret = "3fA9kLm2Qx8ZpR7tYv4WcN1bHs6Ud0Ej"'
        out = secretscan.scan_patch(self.patch("src/__tests__/a.test.ts", line), rules, [])
        self.assertEqual(len(out), 1)
        hint = secretscan.allow_hints(rules, out, [TEST_RULE])[0]
        self.assertIn("rule test-keys covers this path", hint)
        self.assertIn(TEST_RULE["pattern"], hint)
        gh = 'const testKey = "ghp_' + "A1b2C3d4" * 5 + '"'
        out = secretscan.scan_patch(self.patch("src/__tests__/a.test.ts", gh), rules, [])
        self.assertTrue(any(f[3] == "GitHub token" for f in out))
        self.assertIn("never allowlisted", " ".join(secretscan.allow_hints(rules, out, [TEST_RULE])))

    def test_rules_are_validated(self):
        self.assertIsNone(secretscan.rule_problem(TEST_RULE))
        for bad in (dict(TEST_RULE, paths=["**"]), dict(TEST_RULE, pattern=".*"), dict(TEST_RULE, why=""),
                    dict(TEST_RULE, pattern="("), dict(TEST_RULE, paths=["/etc/*"]), dict(TEST_RULE, extra=1)):
            self.assertIsNotNone(secretscan.rule_problem(bad), bad)
        w, problems = workercfg.parse({"worker": {"secret_allowlist": [TEST_RULE]}})
        self.assertEqual(w["secret_allowlist"], [TEST_RULE])
        _w, problems = workercfg.parse({"worker": {"secret_allowlist": [dict(TEST_RULE, paths=["**"])]}})
        self.assertTrue(any("secret_allowlist" in p for p in problems))

    def test_env_rules_and_gitleaks_duplicates(self):
        self.assertEqual(len(secretscan.rules_from_env({"SW_SECRET_ALLOWLIST": json.dumps([TEST_RULE])})), 1)
        self.assertEqual(secretscan.rules_from_env({"SW_SECRET_ALLOWLIST": "not json"}), [])
        f = ("c", "p", 3, "high-entropy value for testKey", "abcd…")
        self.assertEqual(secretscan.drop_allowed_gitleaks([("c", "p", 3, "gitleaks generic", None),
                                                           ("c", "p", 4, "gitleaks generic", None)], [(f, "r")]),
                         [("c", "p", 4, "gitleaks generic", None)])


class PushGuardAllowlist(Host):
    """block-publish.py check_secrets on a real repo: the env allowlist lets the test key through, and the
    refusal names file:line, the rule and the allowlist hint."""

    def check(self, path, line, rules):
        with open(os.path.join(self.repo, path.replace("/", "_")), "w") as fh:
            fh.write(line + "\n")
        self.git("-C", self.repo, "add", "-A")
        self.git("-C", self.repo, "commit", "-qm", "k")
        code = ("import sys, os; sys.path.insert(0, %r); os.environ['SW_SECRET_ALLOWLIST'] = %r\n"
                "import importlib.util as u; s = u.spec_from_file_location('bp', %r); m = u.module_from_spec(s); "
                "s.loader.exec_module(m)\ntry:\n    m.check_secrets(['HEAD'], %r); print('ALLOWED')\n"
                "except m.Deny as e:\n    print('DENY', e)\n") % (
            os.path.join(REPO, "worker", "hooks"), json.dumps(rules),
            os.path.join(REPO, "worker", "hooks", "block-publish.py"), self.repo)
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, PATH="/usr/bin:/bin"))
        return r.stdout + r.stderr

    def test_allowlisted_test_key_passes_and_others_are_named(self):
        rule = dict(TEST_RULE, paths=["*.test.ts"])
        self.assertIn("ALLOWED", self.check("k.test.ts", KEYLINE, [rule]))
        out = self.check("k.ts", KEYLINE, [rule])
        self.assertIn("DENY", out)
        self.assertIn("k.ts:1", out)
        self.assertIn("rule assign-entropy", out)
        self.assertIn("no allowlist rule covers this path", out)


class SingleOrder(Host):
    def approval(self, at):
        return {"approval_ts": int(at * 1000), "kind": "reaction", "how": "👍", "owner": "o", "source": "s"}

    def test_rule_since_is_recorded_once(self):
        t = singlegrant.rule_since(self.state, now=1000.0)
        self.assertEqual(singlegrant.rule_since(self.state, now=5000.0), t)
        with open(os.path.join(self.state, singlegrant.RULES_FILE)) as fh:
            self.assertIn(singlegrant.RULE, json.load(fh))

    def test_eligibility(self):
        task = {"id": "T1", "repo": "wallet", "approved_msg": 5}
        self.assertTrue(singlegrant.eligible(task, self.approval(2000), None, 1000)[0])
        self.assertFalse(singlegrant.eligible(task, self.approval(500), None, 1000)[0])        # older order
        self.assertFalse(singlegrant.eligible(dict(task, backlog="B1"), self.approval(2000), None, 1000)[0])
        self.assertTrue(singlegrant.eligible(dict(task, backlog="B1"), self.approval(2000), "sequence", 1000)[0])
        self.assertFalse(singlegrant.eligible(dict(task, review_pass=True), self.approval(2000), None, 1000)[0])
        self.assertFalse(singlegrant.eligible(task, None, None, 1000)[0])

    def test_single_order_pr_gets_a_segment_and_its_actions(self):
        d = self.d
        singlegrant.rule_since(d.STATE_DIR, now=time.time() - 60)
        task = {"id": "T20261130100000-abc123", "repo": "wallet", "approved_msg": 77}
        ap = self.approval(time.time())
        grants = {}
        g = prwork.make_grant(grants, "wallet", "acme/wallet", 7, "worker/T7-x", task["id"], 77)
        line = d.single_order_segment(task, ap, g, 7, self.w)
        self.assertIn("--segment", line)
        sid = g["segment"]
        self.assertEqual(g["grant_rule"], singlegrant.RULE)
        b = d.load_backlogs()[sid]
        self.assertEqual((b["kind"], b["state"], b["segment"]["prs"]), ("order", "segment", [7]))
        g2 = prwork.make_grant(grants, "wallet", "acme/wallet", 8, "worker/T8-x", task["id"], 77)
        d.single_order_segment(task, ap, g2, 8, self.w)        # same 👍: same segment
        self.assertEqual(g2["segment"], sid)
        self.assertEqual(d.load_backlogs()[sid]["segment"]["prs"], [7, 8])
        old = prwork.make_grant(grants, "wallet", "acme/wallet", 9, "worker/T9-x", "T2", 78)
        self.assertIsNone(d.single_order_segment(dict(task, approved_msg=78), self.approval(time.time() - 7200),
                                                 old, 9, self.w))
        self.assertNotIn("segment", old)
        # the follow-up orders: merge registers a sequence under the segment, as for a backlog
        d.segment_order("T20261130100009-cccccc", {"id": "x", "segment": sid, "repo": "wallet", "pr": 7, "merge": True},
                        None, self.w)
        regs = [x for x in d.load_backlogs().values() if x.get("under_segment") == sid]
        self.assertEqual(len(regs), 1)
        with self.assertRaises(d.Reject):
            d.segment_order("T20261130100010-dddddd", {"id": "y", "segment": sid, "repo": "wallet", "pr": 99,
                                                       "merge": True}, None, self.w)
        d.cancel_backlog(sid)                                  # stop revokes it
        self.assertTrue(d.load_backlogs()[sid]["segment"]["revoked"])


class ClaimsFormat(Host):
    def test_header_is_a_comment_and_reported(self):
        text = claims.FORMAT_HEADER + "\nwallet | src/** | dev-session | #5 | 2026-11-30 | 2026-12-14\n"
        cs, invalid = claims.parse(text)
        self.assertEqual((len(cs), invalid), (1, []))
        self.assertEqual(claims.format_header(text), (claims.FORMAT_VERSION, 1))
        self.assertIsNone(claims.format_problem("1"))
        self.assertIn("version '2'", claims.format_problem("2"))
        p = os.path.join(self.dir, "claims.md")
        with open(p, "w") as fh:
            fh.write(text)
        st = claims.load(p)
        self.assertEqual((st["format"], st["format_line"]), ("1", 1))

    def test_task_py_prints_the_header(self):
        r = subprocess.run([sys.executable, "-B", self.path("task.py"), "claims", "--format"], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[0], claims.FORMAT_HEADER)
        self.assertTrue(claims.FORMAT_HEADER.startswith("# claims-format: 1 |"))
        p = os.path.join(self.dir, "c.md")
        with open(p, "w") as fh:
            fh.write("wallet | src/** | dev-session | #5 | 2026-11-30 | 2026-12-14\n")
        r = subprocess.run([sys.executable, "-B", self.path("task.py"), "claims", "--file", p], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertIn("format header: missing", r.stdout)


class SecondWatch(Host):
    def event(self, eid, kind, text, age=0):
        d = os.path.join(self.data, "tasks", "events")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, eid + ".json")
        with open(p, "w") as fh:
            json.dump({"id": eid, "kind": kind, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age)),
                       "text": text}, fh)
        os.utime(p, (time.time() - age, time.time() - age))

    def notify(self):
        r = subprocess.run([sys.executable, "-B", self.path("task.py"), "notify", "--passes", "1", "--interval", "0"],
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_restart_does_not_replay_delivered_events(self):
        self.event("E20261130100000-aaaaaa", "idle", "WORKER IDLE: nothing to do", age=600)
        self.event("E20261130100001-fedcba", "merge", "MERGED: wallet PR #7", age=500)
        with open(os.path.join(self.data, "tasks", "idle.json"), "w") as fh:
            json.dump({"idle": False, "at": "2026-11-30T10:00:00Z"}, fh)
        first = self.notify()
        self.assertIn("REPLAY (from before this watch started", first)     # no record yet: marked
        self.assertIn("(no longer current: the worker is busy now) WORKER IDLE", first)
        self.event("E20261130100002-cccccc", "merge", "MERGED: wallet PR #8")
        second = self.notify()
        self.assertIn("SECOND WATCH RESTARTED: 2 event(s) already delivered", second)
        self.assertNotIn("PR #7", second)
        self.assertNotIn("WORKER IDLE", second)
        self.assertIn("MERGED: wallet PR #8", second)
        self.assertNotIn("REPLAY", second)
        self.assertNotIn("PR #8", self.notify())


class BatchStatus(Host):
    def test_budget_bounds_the_batch(self):
        t = [0.0]
        calls = []

        def gh_run(token, *args, timeout=60):
            calls.append((args[:3], timeout))
            t[0] += 20
            if args[:2] == ("pr", "view"):
                return 0, json.dumps({"number": int(args[2]), "state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE",
                                      "headRefName": "worker/x", "baseRefName": "main", "statusCheckRollup": [],
                                      "url": "u"})
            return 0, "[]"
        out = statusbatch.answer([("wallet", 1), ("wallet", 2), ("wallet", 3)], lambda r: "acme/wallet", gh_run, "tok",
                                 prwork.status_text, budget=75, clock=lambda: t[0])
        self.assertIn("PR #1", out)
        self.assertIn("not read (the 75 s time budget ran out): wallet #3", out)
        self.assertTrue(all(to <= statusbatch.CALL_MAX for _a, to in calls))

    def test_validation_and_rate(self):
        with self.assertRaises(ValueError):
            statusbatch.valid({"prs": [{"repo": "x", "pr": 1}]}, {"wallet": 1}, workercfg.valid_pr)
        with self.assertRaises(ValueError):
            statusbatch.valid({"prs": [{"repo": "wallet", "pr": n} for n in range(1, 12)]}, {"wallet": 1},
                              workercfg.valid_pr)
        rate = {}
        self.assertTrue(statusbatch.rate_ok(rate, 1000))
        self.assertFalse(statusbatch.rate_ok(rate, 1030))

    def test_task_py_and_dispatcher_round_trip(self):
        r = subprocess.run([sys.executable, "-B", self.path("task.py"), "status", "--prs", "7,8", "--repo", "wallet",
                            "--wait", "0"], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = self.d
        d.gh_run = lambda token, *a, timeout=60, repo=None: (
            (0, json.dumps({"number": int(a[2]), "state": "OPEN", "headRefName": "worker/x", "baseRefName": "main",
                            "statusCheckRollup": [], "url": "u"})) if a[:2] == ("pr", "view") else (0, "[]"))
        d.answer_status_requests({"repos": {"wallet": self.repo}})
        out = os.path.join(d.TASKS, "status")
        (name,) = os.listdir(out)
        with open(os.path.join(out, name)) as fh:
            text = fh.read()
        self.assertIn("status of 2 PR(s)", text)
        self.assertIn("#7", text)
        self.assertIn("#8", text)


if __name__ == "__main__":
    unittest.main()
