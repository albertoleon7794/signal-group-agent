"""Origin-aware state of an earlier run's leftovers (batch B3: findings 12, 28, 28b, 29; RC2, RC3).

- "unpushed" means on no remote-tracking ref: a local branch left at a head that origin already has, or
  that a rewrite of the same tree replaced, is moved to the remote head with no keep/ push;
- a keep/ ref the remote already has at that sha is not pushed again (28b), and keep/ pushes skip the
  repo's pre-push hook (D5);
- a kept worktree stopped mid-merge with HEAD at the remote head has its merge aborted host-side and the
  task starts (29); with unpushed work under the merge it is kept on a keep/ ref as before, and content the
  remote already has (a fixture from the base) is not flagged by the secret scan;
- after the host-side sign-off repair, the local worker/ branch follows the new head (sync_local_branch());
- the guard lets the worker run `git merge --abort` in its task worktree when HEAD is its branch's remote
  head (D6), and nowhere else."""
import os, shutil, sys, tempfile

from common import REPO
from test_session_fixture import GuardCase, sh
from test_worker_signoff_check import WORKER, Repo, make_key
from test_worker_stage_a import PR_BRANCH, TID, StageA
from worker_common import WorkerHome
import test_worker_parallel as twp  # its helpers; not its tests

sys.path.insert(0, os.path.join(REPO, "worker"))
sys.path.insert(0, os.path.join(REPO, "worker", "hooks"))
import secretscan  # noqa: E402
import signoff  # noqa: E402

KEPT = "T20261120000000-aaaaaa"
FAKE_TOKEN = "gh" + "p_" + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv1Wx2"     # obviously fake, split so no scanner sees it


class OriginAware(StageA):
    def local_commit(self, parent, msg="Earlier run: unpushed work", name="earlier.txt"):
        tmp = os.path.join(os.path.dirname(self.work_dir), "mk")
        self.git("-C", self.repo, "worktree", "add", "-q", "--detach", tmp, parent)
        with open(os.path.join(tmp, name), "w") as fh:
            fh.write("earlier\n")
        self.git("-C", tmp, "add", name)
        self.git("-C", tmp, "commit", "-q", "-s", "-m", msg)
        sha = self.git("-C", tmp, "rev-parse", "HEAD")
        self.git("-C", self.repo, "worktree", "remove", "--force", tmp)
        self.git("-C", self.repo, "update-ref", "refs/heads/" + PR_BRANCH, sha)
        return sha

    def keep_refs(self):
        out = self.git("-C", self.origin, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/keep")
        return dict(reversed(line.split()) for line in out.splitlines() if line)

    def events(self):
        return [e["event"] for e in self.worker_log()]

    def kept_worktree(self):
        self.git("-C", self.repo, "fetch", "-q", "origin", f"{PR_BRANCH}:{PR_BRANCH}")
        kept = os.path.join(self.work_dir, ".wk-worktrees", "wallet", KEPT)
        self.git("-C", self.repo, "worktree", "add", "-q", kept, PR_BRANCH)
        return kept

    def base_moves_with_a_conflict(self):
        """origin/main gains revoke.txt (an add/add conflict with the PR) and a fixture holding a token-like
        line: content of the base, already on the remote."""
        tmp = os.path.join(os.path.dirname(self.work_dir), "mk-main")
        self.git("-C", self.repo, "worktree", "add", "-q", "--detach", tmp, "main")
        with open(os.path.join(tmp, "revoke.txt"), "w") as fh:
            fh.write("main's version\n")
        with open(os.path.join(tmp, "fixture.json"), "w") as fh:
            fh.write('{"api_token": "' + FAKE_TOKEN + '"}\n')
        self.git("-C", tmp, "add", ".")
        self.git("-C", tmp, "commit", "-q", "-s", "-m", "Base: fixture")
        self.git("-C", tmp, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.git("-C", self.repo, "worktree", "remove", "--force", tmp)
        self.git("-C", self.repo, "fetch", "-q", "origin", "main:refs/remotes/origin/main")

    def merge_stops(self, kept):
        """The earlier run's merge of the base, stopped on the conflict (MERGE_HEAD left in place)."""
        self.git("-C", kept, "merge", "--no-edit", "origin/main", check=False)
        self.assertEqual(self.git("-C", kept, "rev-parse", "-q", "--verify", "MERGE_HEAD"),
                         self.git("-C", self.repo, "rev-parse", "origin/main"))

    # ---------------------------------------------------------------- F12, F28, F28b: keep/ pushes

    def test_a_local_head_already_on_a_remote_ref_is_reset_with_no_keep_push(self):
        self.github(pr=self.pr())
        tip = self.local_commit("main")                       # diverged, but on origin under another name
        self.git("-C", self.repo, "push", "-q", "origin", f"{tip}:refs/heads/elsewhere")
        self.git("-C", self.repo, "fetch", "-q", "origin", "elsewhere:refs/remotes/origin/elsewhere")
        self.refuse_keep_refs()                               # a keep push would fail the task
        self.run_task(pr=7)
        self.assertIn("- status: done", self.outcome("done", TID))
        self.assertEqual(self.keep_refs(), {})
        self.assertIn("local-branch-reset", self.events())
        self.assertNotIn("keep-ref-pushed", self.events())

    def test_a_rewritten_remote_head_with_the_same_tree_resets_the_local_branch(self):
        """The local branch still at the old head after a message-only rewrite of the remote head (28)."""
        self.github(pr=self.pr())
        old = self.pr_head
        tree = self.git("-C", self.repo, "rev-parse", old + "^{tree}")
        parent = self.git("-C", self.repo, "rev-parse", old + "^")
        new = self.git("-C", self.repo, "commit-tree", tree, "-p", parent, "-m", "Revoke: first pass (clean message)")
        self.git("-C", self.repo, "push", "-q", "--force", "origin", f"{new}:refs/heads/{PR_BRANCH}")
        self.git("-C", self.repo, "update-ref", "refs/heads/" + PR_BRANCH, old)   # stale local head
        self.refuse_keep_refs()
        self.run_task(pr=7)
        self.assertIn("- status: done", self.outcome("done", TID))
        self.assertEqual(self.keep_refs(), {})
        self.assertIn("local-branch-reset", self.events())

    def test_a_keep_ref_already_on_the_remote_is_not_pushed_again(self):
        """28b: the keep ref exists at that exact sha (made by hand): no push, the task goes on."""
        self.github(pr=self.pr())
        tip = self.local_commit("main")
        ref = f"keep/{PR_BRANCH}-{tip[:12]}"
        self.git("-C", self.repo, "push", "-q", "origin", f"{tip}:refs/heads/{ref}")
        self.git("-C", self.repo, "update-ref", "-d", "refs/remotes/origin/" + ref)   # pushed from elsewhere
        self.refuse_keep_refs()                               # any push of it now would fail
        self.run_task(pr=7)
        self.assertIn("- status: done", self.outcome("done", TID))
        self.assertIn("keep-ref-present", self.events())
        self.assertNotIn("keep-ref-pushed", self.events())
        self.assertEqual(self.git("-C", self.repo, "rev-parse", PR_BRANCH), self.pr_head)   # parked, reset

    def test_the_keep_push_skips_the_repos_pre_push_hook(self):
        """F12/F28 (D5): a failing pre-push hook in the repo (a jest run in example-wallet) does not stop
        the dispatcher's keep/ backup."""
        self.github(pr=self.pr())
        hook = os.path.join(self.repo, ".git", "hooks", "pre-push")
        os.makedirs(os.path.dirname(hook), exist_ok=True)
        with open(hook, "w") as fh:
            fh.write("#!/bin/sh\necho 'Cannot find module' >&2\nexit 1\n")
        os.chmod(hook, 0o755)
        tip = self.local_commit("main")
        self.run_task(pr=7)
        self.assertIn("- status: done", self.outcome("done", TID))
        self.assertEqual(self.keep_refs(), {tip: f"refs/heads/keep/{PR_BRANCH}-{tip[:12]}"})
        with open(os.path.join(REPO, "worker", "dispatch.py")) as fh:
            src = fh.read()
        body = src[src.index("def recover_earlier"):src.index("def recovery_text")]
        self.assertEqual(body.count('"--no-verify"'), 1)                 # the keep/ push only
        self.assertEqual(src.count('"--no-verify"'), 1)                  # and nowhere else in the dispatcher

    # ---------------------------------------------------------------- F29: kept worktree mid-merge

    def test_mid_merge_at_the_remote_head_is_aborted_and_the_task_starts(self):
        self.github(pr=self.pr())
        kept = self.kept_worktree()
        self.base_moves_with_a_conflict()
        self.merge_stops(kept)
        self.refuse_keep_refs()
        self.run_task(pr=7)
        md = self.outcome("done", TID)
        self.assertIn("- status: done", md)
        self.assertEqual(self.keep_refs(), {})
        self.assertIn("kept-worktree-merge-aborted", self.events())
        self.assertEqual(self.git("-C", kept, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False), "")
        self.assertEqual(self.git("-C", kept, "status", "--porcelain"), "")
        self.assertEqual(self.git("-C", kept, "rev-parse", "HEAD"), self.pr_head)

    def test_mid_merge_over_unpushed_work_is_kept_and_base_content_is_not_flagged(self):
        self.github(pr=self.pr())
        kept = self.kept_worktree()
        with open(os.path.join(kept, "ours.txt"), "w") as fh:
            fh.write("our unpushed work\n")
        self.git("-C", kept, "add", "ours.txt")
        self.git("-C", kept, "commit", "-q", "-s", "-m", "Earlier run: unpushed")
        ours = self.git("-C", kept, "rev-parse", "HEAD")
        self.base_moves_with_a_conflict()
        self.merge_stops(kept)
        self.run_task(pr=7)
        md = self.outcome("done", TID)
        self.assertIn("- status: done", md)
        self.assertNotIn("looks like a secret", md)
        self.assertIn("kept-worktree-merge-kept", self.events())
        self.assertIn("secretscan-on-remotes", self.events())
        refs = self.keep_refs()
        self.assertEqual(len(refs), 1)
        wip = next(iter(refs))
        self.assertEqual(self.git("-C", self.origin, "rev-parse", wip + "^"), ours)   # snapshot over our commit
        self.assertIn(FAKE_TOKEN, self.git("-C", self.origin, "show", wip + ":fixture.json"))

    def test_a_secret_of_our_own_under_a_merge_is_still_flagged(self):
        self.github(pr=self.pr())
        kept = self.kept_worktree()
        with open(os.path.join(kept, "ours.txt"), "w") as fh:
            fh.write("password = 'Zq8Lm2Vx7Rt4Np1Ks9Wd3Hy6'\n")
        self.git("-C", kept, "add", "ours.txt")
        self.git("-C", kept, "commit", "-q", "-s", "-m", "Earlier run: unpushed")
        self.base_moves_with_a_conflict()
        self.merge_stops(kept)
        self.run_task(pr=7)
        md = self.outcome("done", TID)
        self.assertIn("- status: failed", md)
        self.assertIn("looks like a secret", md)
        self.assertIn("ours.txt", md)
        self.assertNotIn("fixture.json", md)
        self.assertEqual(self.keep_refs(), {})


class DropOnRemotes(GuardCase):
    """secretscan.drop_on_remotes() on its own: identical file, identical line, and our own new line."""
    def test_identical_content_is_dropped_new_content_kept(self):
        r = self.repo
        self.write(r, "fx.json", "{\n  \"api_token\": \"" + FAKE_TOKEN + "\"\n}\n")
        sh("git", "add", ".", cwd=r)
        sh("git", "commit", "-qm", "fixture", cwd=r)
        sh("git", "push", "-q", "origin", "HEAD:refs/heads/base", cwd=r)
        sh("git", "fetch", "-q", "origin", "base:refs/remotes/origin/base", cwd=r)
        self.write(r, "fx.json", "{\n  \"note\": 1,\n  \"api_token\": \"" + FAKE_TOKEN + "\"\n}\n")   # moved line
        self.write(r, "mine.txt", "secret = 'Zq8Lm2Vx7Rt4Np1Ks9Wd3Hy6'\n")
        sh("git", "add", ".", cwd=r)
        sh("git", "commit", "-qm", "ours", cwd=r)
        head = sh("git", "rev-parse", "HEAD", cwd=r).strip()
        found = [(head, "fx.json", 3, "GitHub token", "ghp_…"), (head, "mine.txt", 1, "high-entropy", "Zq8L…"),
                 ("", "(gitleaks report unreadable)", None, "gitleaks finding", None)]
        kept, dropped = secretscan.drop_on_remotes(r, found)
        self.assertEqual(dropped, found[:1])
        self.assertEqual(kept, found[1:])


class GuardMergeAbort(GuardCase):
    """D6: `git merge --abort` in the worker's task worktree when HEAD is its branch's remote head."""
    def setUp(self):
        super().setUp()
        self.wt = os.path.join(self.work_dir, ".wk-worktrees", "r", "T1")
        sh("git", "worktree", "add", "-q", "-b", "worker/T1-x", self.wt, cwd=self.repo)
        self.write(self.wt, "a.txt", "ours\n")
        sh("git", "-c", "user.name=W", "-c", "user.email=w@x", "commit", "-qam", "w1", cwd=self.wt)
        sh("git", "push", "-q", "origin", "worker/T1-x", cwd=self.wt)        # tracking ref at HEAD
        sh("git", "switch", "-q", "-c", "side", "main", cwd=self.repo)
        self.write(self.repo, "a.txt", "theirs\n")
        sh("git", "-c", "user.name=W", "-c", "user.email=w@x", "commit", "-qam", "base", cwd=self.repo)
        sh("git", "switch", "-q", "main", cwd=self.repo)
        with self.assertRaises(AssertionError):                         # stopped on the conflict, as wanted
            sh("git", "-c", "user.name=W", "-c", "user.email=w@x", "merge", "--no-edit", "side", cwd=self.wt)
        self.env.update(SAS_TASK_WORKTREE=self.wt, SAS_TASK_BRANCH="worker/T1-x")

    def test_allowed_at_the_remote_head(self):
        self.assertAllowed("git merge --abort", cwd=self.wt)

    def test_denied_with_unpushed_work_under_the_merge(self):
        sh("git", "update-ref", "refs/remotes/origin/worker/T1-x", "main", cwd=self.wt)
        self.assertDenied("git merge --abort", cwd=self.wt)

    def test_denied_outside_the_task_and_for_other_verbs(self):
        self.assertDenied("git merge --quit", cwd=self.wt)
        self.env.pop("SAS_TASK_WORKTREE")
        self.assertDenied("git merge --abort", cwd=self.wt)


class SyncLocalBranch(WorkerHome):
    """RC3: after the host-side sign-off repair, the local worker/ branch moves to the new head, and a clean
    kept worktree holding it is detached; a branch with its own unpushed work is left alone."""
    def setUp(self):
        super().setUp()
        self.d = twp.load_dispatch()
        os.makedirs(self.state, exist_ok=True)
        self.tmp = tempfile.mkdtemp(prefix="sync-local-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        key, signers = make_key(self.tmp)
        for k, v in (("SW_SIGNING_KEY", key), ("SW_ALLOWED_SIGNERS", signers)):
            os.environ[k] = v
            self.addCleanup(os.environ.pop, k, None)
        self.r = Repo(self.tmp, key, signers)
        self.r.commit("a.txt", "a\n", "base")
        self.r.git("switch", "-q", "-c", "worker/x")
        self.head = self.r.commit("b.txt", "b\n", "no trailer", s=False, who=WORKER)
        self.r.git("switch", "-q", "main")
        self.origin = os.path.join(self.tmp, "origin.git")
        self.r.git("init", "-q", "--bare", self.origin)
        self.r.git("push", "-q", self.origin, "main", "worker/x")
        self.r.git("update-ref", "refs/remotes/origin/main", "main")
        self.r.git("update-ref", "refs/remotes/wk-signoff/pr-7", self.head)
        self.wts = os.path.join(self.tmp, "wts")
        self.kept = os.path.join(self.wts, "wallet", KEPT)
        os.makedirs(os.path.dirname(self.kept))
        self.r.git("worktree", "add", "-q", self.kept, "worker/x")
        self.d.SIGNOFF_STATE = os.path.join(self.state, "signoff-repairs.json")
        self.d.worktrees_root = lambda work_dir=None: self.wts

    def ctx(self):
        res = signoff.check(self.r.out, "main", self.head, "worker@example.org")
        return {"path": self.r.path, "token": None, "up": "o/wallet", "pr": 7, "base": "main",
                "base_ref": "refs/remotes/origin/main", "branch": "worker/x", "head": self.head, "push_url": self.origin,
                "author": "workeracct", "res": res, "require": True}

    def local(self):
        return self.r.git("rev-parse", "refs/heads/worker/x").stdout.strip()

    def test_the_local_branch_follows_the_repaired_head(self):
        new = self.d.signoff_fix("wallet", self.ctx(), "workeracct", "test")
        self.assertNotEqual(new, self.head)
        self.assertEqual(self.local(), new)
        self.assertEqual(self.r.git("rev-parse", "--abbrev-ref", "HEAD", cwd=self.kept).stdout.strip(), "HEAD")
        self.assertEqual(self.r.git("rev-parse", "HEAD", cwd=self.kept).stdout.strip(), self.head)   # same commit

    def test_a_dirty_kept_worktree_leaves_the_branch_for_create_worktree(self):
        with open(os.path.join(self.kept, "b.txt"), "a") as fh:
            fh.write("edited\n")
        self.d.signoff_fix("wallet", self.ctx(), "workeracct", "test")
        self.assertEqual(self.local(), self.head)

    def test_own_unpushed_work_is_left_alone(self):
        self.r.git("worktree", "remove", "--force", self.kept)
        self.r.git("switch", "-q", "worker/x")
        ahead = self.r.commit("c.txt", "c\n", "unpushed", who=WORKER)
        self.r.git("switch", "-q", "main")
        new = self.d.signoff_fix("wallet", self.ctx(), "workeracct", "test")
        self.assertNotEqual(new, self.head)
        self.assertEqual(self.local(), ahead)
        self.assertEqual(self.d.sync_local_branch(self.r.path, "worker/x", self.head, new, "test"), "kept")

    def test_returns_without_raising_when_there_is_no_local_branch(self):
        self.assertEqual(self.d.sync_local_branch(self.r.path, "worker/none", self.head, self.head, "test"), "absent")


if __name__ == "__main__":
    import unittest
    unittest.main()
