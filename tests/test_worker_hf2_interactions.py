"""local/harness-fixes-2: where local/enqueue and local/signing-fixes meet.
  - a sign-off-only rewrite pushed with the same-tree force push keeps a CLEARED clearance valid (the
    clearance gate accepts a commit with the same tree as the one cleared), and a content change does not;
  - a repo hot-reloaded after start.sh (its per-task safe.directory) still gets the worker's
    allowed_signers named to the publishing hook, and both sets of GIT_CONFIG_* entries survive;
  - the overlap check ignores untracked build output in a running task's worktree (the rule
    settle_untracked() applies to a kept worktree's leftovers)."""
import json, os, subprocess, sys, unittest

from common import REPO
import test_worker_merge as twm  # modules, not classes: importing a TestCase class would run its tests here too
import test_worker_signing as tws
from test_worker_enqueue import RULE, PARTNER, rv
from test_worker_signing import BR, HAVE_KEYGEN, keygen

sys.path.insert(0, os.path.join(REPO, "worker"))
import merging  # noqa: E402


def own_tests_only(cls):
    """Run only the tests this class defines, not the ones it inherits from the fixture it reuses."""
    for name in dir(cls):
        if name.startswith("test") and name not in vars(cls):
            setattr(cls, name, None)
    return cls


@unittest.skipUnless(HAVE_KEYGEN, "no ssh-keygen")
@own_tests_only
class SameTreeKeepsClearance(tws.SigningGuard):
    def tree(self, sha):
        r = subprocess.run(["git", "-C", self.origin, "rev-parse", "--verify", "--quiet", sha + "^{tree}"],
                           capture_output=True, text=True, timeout=20)
        return r.stdout.strip() or None

    def clearance_at(self, cleared, head):
        reviews = [rv(f"CLEARED at {cleared}\n\nLooks good.", "2026-11-29T10:00:00Z")]
        return merging.clearance(reviews, RULE, head, None, self.tree)

    def force_push(self, old):
        cmd = f"git push --force-with-lease={BR}:{old} origin {BR}"
        self.assertIsNone(self.h(cmd, open_pr="1"))                   # the hook allows it
        self.git("-C", self.wt, "push", "-q", f"--force-with-lease={BR}:{old}", "origin", BR)
        return self.git("-C", self.origin, "rev-parse", BR)

    def test_amend_signoff_only_keeps_a_cleared_clearance(self):
        old = self.pushed_without_signoff()
        self.assertTrue(self.clearance_at(old, old)[0])
        self.sgit("-C", self.wt, "commit", "-q", "--amend", "--no-edit", "-s", "-S")
        new = self.force_push(old)
        self.assertNotEqual(new, old)
        ok, how, kind = self.clearance_at(old, new)
        self.assertTrue(ok, how)
        self.assertIsNone(kind)
        self.assertIn("same tree", how)
        self.assertIn(PARTNER, how)

    def test_rebase_signoff_of_several_pushed_commits_keeps_it(self):
        self.commit("First, signed off")
        old = self.pushed_without_signoff()
        self.assertIsNone(self.h("git rebase -S --signoff origin/main", open_pr="1"))
        self.sgit("-C", self.wt, "rebase", "-q", "-S", "--signoff", "origin/main")
        new = self.force_push(old)
        self.assertNotEqual(new, old)
        self.assertTrue(self.clearance_at(old, new)[0])

    def test_a_content_change_is_neither_pushed_nor_cleared(self):
        old = self.pushed_without_signoff()
        self.commit("More content")                                   # a different tree
        new = self.git("-C", self.wt, "rev-parse", "HEAD")
        self.assertIsNotNone(self.h(f"git push --force-with-lease={BR}:{old} origin {BR}", open_pr="1"))
        self.git("-C", self.wt, "push", "-q", "origin", BR)           # a plain fast-forward, as it would be
        ok, why, kind = self.clearance_at(old, new)
        self.assertFalse(ok)
        self.assertEqual(kind, "stale")


@unittest.skipUnless(HAVE_KEYGEN, "no ssh-keygen")
@own_tests_only
class HotReloadedRepoKeepsTheSigners(twm.Host):
    def setUp(self):
        super().setUp()
        old = self.d.workercfg.WORK_DIR
        self.d.workercfg.WORK_DIR = self.work_dir
        self.addCleanup(setattr, self.d.workercfg, "WORK_DIR", old)

    def settings(self, repo, repo_dir, tmp):
        p = self.d.task_settings("T20261129000000-aaaaaa", repo, tmp, [("user.name", "x")],
                                 {"SW_TASK_BRANCH": "worker/T-x"}, repo_dir=repo_dir)
        with open(p) as fh:
            s = json.load(fh)
        env = s["env"]
        pairs = [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"]))]
        cmds = [h["command"] for m in s["hooks"].get("PreToolUse", []) for h in m["hooks"]]
        return pairs, cmds

    def test_new_repo_task_has_safe_directory_and_the_hook_signers(self):
        keygen(os.path.join(self.home, ".claude-signal-worker", "signing_key"))
        with open(os.path.join(self.home, ".gitconfig"), "a") as fh:
            fh.write("[user]\n\tname = Dev User\n\temail = dev@example.org\n")
        r = subprocess.run(["bash", os.path.join(REPO, "worker", "start.sh"), "--render-only"], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        vault = os.path.join(self.work_dir, "vault")
        os.makedirs(vault)
        self.git("init", "-q", "-b", "main", vault)
        self.set_worker(repos={"wallet": self.repo, "vault": vault})
        tmp = os.path.join(self.tmp_root, "t")
        os.makedirs(tmp)
        signers = os.path.join(self.home, ".signal-worker-ro", "allowed_signers")
        for repo, path, new in (("vault", vault, True), ("wallet", self.repo, False)):
            with self.subTest(repo=repo):
                pairs, cmds = self.settings(repo, path, tmp)
                self.assertIn(("gpg.ssh.allowedSignersFile", signers), pairs)
                self.assertIn(("user.name", "x"), pairs)
                self.assertEqual(("safe.directory", vault) in pairs, new)
                hooks = [c for c in cmds if "block-publish.py" in c]
                self.assertTrue(hooks)
                for c in hooks:
                    self.assertIn(f"SW_ALLOWED_SIGNERS={signers}", c)
                    self.assertIn("SW_TASK_BRANCH=worker/T-x", c)
                guards = [c for c in cmds if "protect-unpushed" in c]
                self.assertTrue(guards)
                self.assertEqual(all(":" + vault in c for c in guards), new)


@own_tests_only
class OverlapIgnoresBuildOutput(twm.Host):
    def test_untracked_build_output_is_not_an_overlap(self):
        d = self.d
        wt = os.path.join(self.work_dir, ".wk-worktrees", "wallet", "T5")
        self.git("-C", self.repo, "worktree", "add", "-q", "-b", "worker/T5-x", wt)
        os.makedirs(os.path.join(wt, "node_modules", "pkg"))
        with open(os.path.join(wt, "node_modules", "pkg", "index.js"), "w") as fh:
            fh.write("x\n")
        with open(os.path.join(wt, "notes.txt"), "w") as fh:
            fh.write("y\n")
        active = {"T5": {"repo": "wallet", "branch": "worker/T5-x", "worktree": wt, "base_sha": None}}
        others = d.active_work("wallet", self.repo, None, None, None, active)
        self.assertEqual(len(others), 1)
        files = others[0][2]
        self.assertIn("notes.txt", files)
        self.assertFalse([f for f in files if f.startswith("node_modules")], files)
        self.assertEqual(merging.overlaps(["node_modules/pkg/index.js"], others), [])


if __name__ == "__main__":
    unittest.main()
